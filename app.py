import os
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from flask import (Flask, abort, jsonify, make_response, redirect, render_template, request, send_from_directory,
                   url_for)

import sso
from ronovo_portfolio_auth import portfolio_sso, web_session
from ronovo_portfolio_auth.accounts import PASSWORD_RULE, USERNAME_RULE, AccountError, Accounts, database
from ronovo_portfolio_auth.security_questions import MAX_ANSWER_LENGTH, QUESTIONS
from data import SITE

ROOT = Path(__file__).parent
DATA_DIR = Path(os.environ.get("DATA_DIR", ROOT / "data"))
DATA_DIR.mkdir(exist_ok=True)
CONSTRUCTION_FLAG = DATA_DIR / "construction"

app = Flask(__name__)
app.url_map.strict_slashes = False
web_session.configure(app, "portfolio", DATA_DIR)
app.jinja_env.globals.update(csrf_token=web_session.csrf_token, MAX_ANSWER_LENGTH=MAX_ANSWER_LENGTH,
                             PASSWORD_RULE=PASSWORD_RULE, USERNAME_RULE=USERNAME_RULE)
accounts = Accounts(database(DATA_DIR / "accounts.db"))
login = web_session.LoginSession(accounts)
SSO_KEY = sso.private_key()
APP_DOMAIN = os.environ.get("PORTFOLIO_APP_DOMAIN", "").strip()

DIST = ROOT / "frontend" / "dist"
if not (DIST / "index.html").exists():
    raise RuntimeError("frontend/dist is missing: run npm run build in frontend/ first")
PAGES = [
    ("home", "/", "Home"),
    ("projects", "/projects", "Projects"),
    ("about", "/about", "About"),
]
NAV = [(endpoint, label) for endpoint, _, label in PAGES]


def react_page():
    return send_from_directory(DIST, "index.html")


for endpoint, rule, _ in PAGES:
    app.add_url_rule(rule, endpoint, react_page)


@app.get("/assets/<path:filename>")
def react_assets(filename):
    return send_from_directory(DIST / "assets", filename, max_age=365 * 24 * 60 * 60)


PROJECT_PAGES = {p["page"]: p for p in SITE["projects"] if "page" in p}
TAGS = sorted({tag for p in SITE["projects"] for tag in p.get("tags", [])}, key=str.lower)

# The link of each app with portfolio login. Its address is the only place that app's login token is sent.
SSO_APPS = {
    item["app"]: link
    for item in SITE["projects"] if "app" in item
    for link in item["links"] if "port" in link
}


def project_json(item):
    return {
        "title": item["title"],
        "category": item["category"],
        "desc": item["desc"],
        "tags": item.get("tags", []),
        "featured": item.get("featured", False),
        "thumb": url_for("static", filename=item["thumb"]) if "thumb" in item else None,
        "source": item.get("source"),
        "about": url_for("project_page", slug=item["page"]) if "page" in item else None,
        "links": [link_json(item, link) for link in item.get("links", [])],
    }


def link_json(item, link):
    if "url" in link:
        href = link["url"]
    elif link.get("run"):
        href = url_for("run_page", slug=item["page"])
    else:
        href = app_url(link)
    return {"label": link["label"], "href": href}


@app.get("/api/site")
def api_site():
    return jsonify(
        name=SITE["name"],
        tagline=SITE["tagline"],
        intro=SITE["intro"],
        nav=[{"label": label, "href": url_for(endpoint)} for endpoint, label in NAV],
        account=account_name(),
        categories=[{"name": name, "blurb": blurb} for name, blurb in SITE["categories"].items()],
        themes=[{"name": group, "themes": [{"id": theme_id, "label": label} for theme_id, label in themes.items()]}
                for group, themes in SITE["themes"].items()],
        tags=TAGS,
        projects=[project_json(p) for p in SITE["projects"]],
    )


# The pages link their assets relatively, so the bare slug must redirect to the trailing-slash URL.
@app.route("/projects/<slug>/", defaults={"filename": "index.html"}, strict_slashes=True)
@app.route("/projects/<slug>/<path:filename>")
def project_page(slug, filename):
    if slug not in PROJECT_PAGES:
        abort(404)
    return send_from_directory(ROOT / "pages" / slug, filename)


COVERAGE_DIR = ROOT / "coverage"


# The test coverage reports. Their pages also link their files relatively, so /coverage redirects to /coverage/.
@app.get("/coverage/", defaults={"path": ""}, strict_slashes=True)
@app.get("/coverage/<path:path>")
def coverage(path):
    if not path or path.endswith("/"):
        path += "index.html"
    return send_from_directory(COVERAGE_DIR, path)


# Each RuneLite plugin's run page also explains loading the other one with this Gradle task.
RUNELITE_PLUGINS = {
    "leagues-task-plugin": ("ronovos-sync-tool", "runWithSyncTool"),
    "ronovos-sync-tool": ("leagues-task-plugin", "runWithLeagues"),
}


@app.get("/projects/<slug>/run")
def run_page(slug):
    if slug not in RUNELITE_PLUGINS:
        abort(404)
    other, run_both = RUNELITE_PLUGINS[slug]
    return render_template("run-plugin.html", page="projects", plugin=PROJECT_PAGES[slug],
                           other=PROJECT_PAGES[other], run_both=run_both,
                           tracker_url=app_url(SSO_APPS["osrs-tracker"]))


def this_host():
    return urlsplit("//" + request.host).hostname


@app.template_global()
def app_url(link):
    if APP_DOMAIN:
        return f"https://{link['subdomain']}.{APP_DOMAIN}/"
    host, port = this_host(), link["port"]
    return f"http://[{host}]:{port}/" if ":" in host else f"http://{host}:{port}/"


def account_name():
    account = login.account()
    return account and account.username


def next_url(default="account"):
    """Where to go after logging in: the next path asked for, when it is on this site, or default"""
    return portfolio_sso.safe_next(request.values.get("next")) or url_for(default)


@app.context_processor
def inject_site():
    return {"site": SITE, "nav": NAV, "year": date.today().year, "account": account_name()}


@app.route("/account/login", methods=["GET", "POST"], defaults={"mode": "login"}, endpoint="login")
@app.route("/account/register", methods=["GET", "POST"], defaults={"mode": "register"}, endpoint="register")
def account_form(mode):
    error = None
    username = request.form.get("username", "").strip()
    question = request.form.get("question", "")
    if request.method == "POST":
        web_session.check_csrf()
        try:
            if mode == "login":
                login.log_in(accounts.check_login(username, request.form.get("password", "")))
            else:
                login.log_in(accounts.register(username, web_session.new_password(), question,
                                               request.form.get("answer", "")))
            return redirect(next_url("home" if mode == "register" else "account"))
        except AccountError as e:
            error = str(e)
    return render_template("account/form.html", page="account", mode=mode, error=error, username=username,
                           question=question, questions=QUESTIONS, next=request.values.get("next", ""),
                           was_reset="reset" in request.args)


@app.get("/account")
def account():
    if login.account() is None:
        return redirect(url_for("login"))
    return render_template("account/index.html", page="account")


@app.route("/account/reset", methods=["GET", "POST"])
def reset_password():
    """Step one takes a username and shows its security question. Step two takes the answer and a new password."""
    error = question = None
    username = request.form.get("username", "").strip()
    if request.method == "POST":
        web_session.check_csrf()
        try:
            question = accounts.security_question(username)
            if "answer" in request.form:
                accounts.reset_password(username, request.form["answer"], web_session.new_password())
                return redirect(url_for("login", reset=1, next=portfolio_sso.safe_next(request.form.get("next"))))
        except AccountError as e:
            error = str(e)
    return render_template("account/reset.html", page="account", error=error, username=username if question else "",
                           question=question, next=request.values.get("next", ""))


@app.post("/account/logout")
def logout():
    web_session.check_csrf()
    login.log_out()
    return redirect(url_for("home"))


def is_app_origin(origin):
    """Whether origin is the address of an app with portfolio login."""
    return origin + "/" in {app_url(link) for link in SSO_APPS.values()}


def sso_callback_url(app_id):
    """The only address a login token for app_id is ever posted to: /sso/callback on that app's address."""
    link = SSO_APPS.get(app_id)
    return None if link is None else app_url(link) + portfolio_sso.CALLBACK_PATH


@app.get("/sso/authorize")
def sso_authorize():
    if SSO_KEY is None:
        abort(503)
    app_id = request.args.get(portfolio_sso.APP_PARAM, "")
    callback = sso_callback_url(app_id)
    if callback is None or request.args.get(portfolio_sso.RETURN_PARAM, "") != callback:
        abort(400)
    account = login.account()
    if account is None:
        return redirect(url_for("login", next=request.full_path))
    state = request.args.get(portfolio_sso.STATE_PARAM, "")
    token = portfolio_sso.issue(SSO_KEY, app_id, account.id, account.username, state)
    response = make_response(render_template("account/sso.html", page="account", return_url=callback, token=token,
                                             state=state))
    response.headers["Cache-Control"] = "no-store"
    return response


# Lets an app's page show who is logged in here. Only the apps' own pages may read it, with the login cookie.
@app.get("/sso/me")
def sso_me():
    origin = request.headers.get("Origin", "")
    if not is_app_origin(origin):
        abort(403)
    response = jsonify(username=account_name())
    response.headers.update({"Access-Control-Allow-Origin": origin, "Access-Control-Allow-Credentials": "true",
                             "Vary": "Origin", "Cache-Control": "no-store"})
    return response


@app.before_request
def construction_mode():
    if request.endpoint == "static" or not CONSTRUCTION_FLAG.exists():
        return None
    response = make_response(render_template("construction.html"), 503)
    response.headers.update({"Retry-After": "3600", "Cache-Control": "no-store"})
    return response


@app.after_request
def security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    return response


@app.errorhandler(404)
def not_found(_error):
    return react_page(), 404


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1")
