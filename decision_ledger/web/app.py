"""The web application: review interface, team administration, API, billing webhooks."""
from __future__ import annotations

import hmac
import json
import urllib.parse
import mimetypes
import re
import secrets
import threading
import traceback
from pathlib import Path

from .. import auth, billing, core, importers, integrations
from ..db import connect, now
from . import ui
from .http import HTTPError, Request, Response, json_response, redirect, security_headers
from .ui import h

STATIC = Path(__file__).parent / "static"
ROUTES: list[tuple[str, re.Pattern, str, dict]] = []


def route(method: str, pattern: str, **opts):
    def deco(fn):
        ROUTES.append((method, re.compile("^" + pattern + "$"), fn.__name__, opts))
        return fn
    return deco


class App:
    def __init__(self, cfg):
        self.cfg = cfg
        self.local = threading.local()
        self.throttle = auth.Throttle()
        self.flashes: dict[str, list] = {}
        self.local_login_token = secrets.token_urlsafe(32) if cfg.edition == "local" else None
        self.setup_token = cfg.setup_token or (secrets.token_urlsafe(18) if cfg.edition != "local" else "")
        self.limit_checker = billing.make_limit_checker(cfg)
        db = connect(cfg.db_path)
        if cfg.edition == "local":
            core.ensure_local(db)
        db.close()

    # ------------------------------------------------------------ plumbing
    @property
    def db(self):
        if getattr(self.local, "db", None) is None:
            self.local.db = connect(self.cfg.db_path)
        return self.local.db

    def __call__(self, environ, start_response):
        req = Request(environ, max_body=self.cfg.max_upload_mb * 1024 * 1024 + 65536, trust_proxy=self.cfg.trust_proxy)
        try:
            resp = self.dispatch(req)
        except HTTPError as e:
            resp = self.error_page(req, e.status, e.message)
        except core.LedgerError as e:
            resp = self.error_page(req, e.status, str(e))
        except Exception:  # pragma: no cover - logged, generic message to the client
            traceback.print_exc()
            resp = self.error_page(req, 500, "Something went wrong. The error was logged on the server.")
        security_headers(resp, self.cfg.secure_cookies)
        start_response(f"{resp.status} {_reason(resp.status)}", resp.headers)
        return [resp.body]

    def dispatch(self, req: Request) -> Response:
        if self.cfg.edition == "local":
            host = req.host.split(":")[0]
            if host not in ("127.0.0.1", "localhost", "[::1]", "::1"):
                raise HTTPError(403, "The local edition only answers on localhost.")
        if req.path.startswith("/static/"):
            return self.static(req)
        for method, pattern, name, opts in ROUTES:
            m = pattern.match(req.path)
            if m and (method == req.method or (method == "GET" and req.method == "HEAD")):
                break
        else:
            if any(p.match(req.path) for _, p, _, _ in ROUTES):
                raise HTTPError(405)
            raise HTTPError(404, "Page not found.")
        handler = getattr(self, name)
        if opts.get("api") or opts.get("webhook"):
            return handler(req, **m.groupdict())
        self.load_session(req)
        if req.method == "POST" and not opts.get("public_post"):
            self.check_csrf(req)
        if not opts.get("public") and not req.state.get("user"):
            return redirect("/login?next=" + req.path if self.cfg.multi_user else "/local-help")
        return handler(req, **m.groupdict())

    def load_session(self, req: Request) -> None:
        row = auth.session_user(self.db, req.cookies.get("dl_session"))
        req.state["user"] = row
        req.state["csrf"] = row["csrf"] if row else req.cookies.get("dl_pre", "")
        if not row:
            return
        orgs = core.user_orgs(self.db, row["id"])
        req.state["orgs"] = orgs
        want = req.cookies.get("dl_org")
        org = next((o for o in orgs if want and str(o["id"]) == want), orgs[0] if orgs else None)
        req.state["org"] = org
        req.state["actor"] = core.actor_for(self.db, row["id"], org["id"]) if org else None

    def check_csrf(self, req: Request) -> None:
        sent = req.form.get("csrf") or req.headers.get("x-csrf-token", "")
        expected = req.state.get("csrf") or ""
        if not expected or not hmac.compare_digest(sent, expected):
            raise HTTPError(403, "The form expired or came from another site. Reload the page and try again.")
        origin = req.headers.get("origin")
        if origin and origin != "null":
            host = re.sub(r"^https?://", "", origin)
            if host != req.host:
                raise HTTPError(403, "Cross-site request refused.")

    def actor(self, req) -> core.Actor:
        a = req.state.get("actor")
        if not a:
            raise HTTPError(403, "You are not a member of any organization yet.")
        return a

    def flash(self, req, kind: str, msg: str) -> None:
        key = req.cookies.get("dl_session") or ""
        if key:
            self.flashes.setdefault(key, []).append((kind, msg))

    def render(self, req: Request, title: str, body: str, status: int = 200) -> Response:
        flash = self.flashes.pop(req.cookies.get("dl_session") or "", [])
        ctx = {"user": req.state.get("user"), "orgs": req.state.get("orgs"), "org": req.state.get("org"),
               "csrf": req.state.get("csrf", ""), "flash": flash, "multi_user": self.cfg.multi_user,
               "edition": self.cfg.edition, "path": req.path,
               "source_url": self.cfg.source_url if self.cfg.source_url.startswith("https://") else ""}
        resp = Response(ui.layout(title, body, ctx=ctx), status)
        if not req.state.get("user") and not req.cookies.get("dl_pre"):
            pre = secrets.token_urlsafe(24)
            req.state["csrf"] = pre
            ctx["csrf"] = pre
            resp = Response(ui.layout(title, body.replace("__PRECSRF__", pre), ctx=ctx), status)
            resp.set_cookie("dl_pre", pre, secure=self.cfg.secure_cookies, same_site="Strict")
        else:
            resp.body = resp.body.replace(b"__PRECSRF__", h(req.state.get("csrf", "")).encode())
        return resp

    def error_page(self, req: Request, status: int, message: str) -> Response:
        if req.path.startswith("/api/") or req.path.startswith("/webhooks/"):
            return json_response({"error": message}, status)
        if "user" not in req.state:
            try:
                self.load_session(req)
            except Exception:
                req.state["user"] = None
        body = ui.page_header({404: "Not found", 403: "Not allowed", 402: "Plan limit reached"}.get(status, "Something went wrong"))
        body += f'<div class="card"><p>{h(message)}</p><p><a href="/">Back to projects</a></p></div>'
        return self.render(req, "Error", body, status)

    def static(self, req: Request) -> Response:
        name = req.path[len("/static/"):]
        if "/" in name or name.startswith("."):
            raise HTTPError(404)
        f = STATIC / name
        if not f.is_file():
            raise HTTPError(404)
        resp = Response(f.read_bytes(), 200, mimetypes.guess_type(name)[0] or "application/octet-stream")
        return resp

    def start_session(self, req: Request, user_id: int, dest: str = "/") -> Response:
        raw, _ = auth.create_session(self.db, user_id, self.cfg.session_days)
        resp = redirect(dest)
        resp.set_cookie("dl_session", raw, max_age=self.cfg.session_days * 86400, secure=self.cfg.secure_cookies)
        resp.delete_cookie("dl_pre")
        return resp

    # ------------------------------------------------------------ public pages and sign-in
    @route("GET", "/healthz", public=True)
    def healthz(self, req):
        self.db.execute("SELECT 1").fetchone()
        return json_response({"ok": True})

    @route("GET", "/local-login", public=True)
    def local_login(self, req):
        if self.cfg.edition != "local":
            raise HTTPError(404)
        if not hmac.compare_digest(req.query.get("token", ""), self.local_login_token or ""):
            raise HTTPError(403, "This sign-in link is not valid. Use the link printed by `decision-ledger serve`.")
        actor = core.ensure_local(self.db)
        return self.start_session(req, actor.user_id)

    @route("GET", "/local-help", public=True)
    def local_help(self, req):
        body = ui.page_header("Open Decision Ledger from your terminal")
        body += ('<div class="card"><p>The local edition only accepts the private sign-in link that '
                 '<code>decision-ledger serve</code> prints when it starts. Copy that link into this browser.</p></div>')
        return self.render(req, "Sign in", body)

    @route("GET", "/login", public=True)
    def login_form(self, req, error: str = ""):
        if not self.cfg.multi_user:
            return redirect("/local-help")
        if self.needs_setup():
            return redirect("/setup")
        nxt = req.query.get("next", "/")
        err = f'<div class="flash flash-error" role="alert">{h(error)}</div>' if error else ""
        signup = '<p>New here? <a href="/signup">Create an account</a></p>' if self.cfg.allow_signup else ""
        body = f"""<div class="narrow">{ui.page_header("Sign in")}{err}
<form method="post" action="/login" class="card stack">
<input type="hidden" name="csrf" value="__PRECSRF__"><input type="hidden" name="next" value="{h(nxt)}">
{ui.field("email", "Email", type="email", required=True, autocomplete="username")}
{ui.field("password", "Password", type="password", required=True, autocomplete="current-password")}
<button class="btn primary" type="submit">Sign in</button></form>{signup}</div>"""
        return self.render(req, "Sign in", body, 400 if error else 200)

    @route("POST", "/login", public=True)
    def login(self, req):
        email = (req.form.get("email") or "").strip().lower()
        keys = (f"ip:{req.ip}", f"email:{email}")
        if self.throttle.blocked(*keys):
            return self.login_form(req, error="Too many attempts. Wait ten minutes and try again.")
        user = auth.authenticate(self.db, email, req.form.get("password", ""))
        if not user:
            self.throttle.hit(*keys)
            return self.login_form(req, error="Email or password is incorrect.")
        self.throttle.reset(f"email:{email}")
        nxt = req.form.get("next") or "/"
        return self.start_session(req, user["id"], nxt if nxt.startswith("/") and not nxt.startswith("//") else "/")

    @route("POST", "/logout")
    def logout(self, req):
        auth.end_session(self.db, req.cookies.get("dl_session"))
        resp = redirect("/login" if self.cfg.multi_user else "/local-help")
        resp.delete_cookie("dl_session")
        return resp

    def needs_setup(self) -> bool:
        return self.cfg.multi_user and not self.db.execute("SELECT 1 FROM users WHERE password_hash IS NOT NULL LIMIT 1").fetchone()

    @route("GET", "/setup", public=True)
    def setup_form(self, req, error: str = ""):
        if not self.needs_setup():
            return redirect("/login")
        err = f'<div class="flash flash-error" role="alert">{h(error)}</div>' if error else ""
        body = f"""<div class="narrow">{ui.page_header("Set up Decision Ledger", "Create the first administrator account.")}{err}
<form method="post" action="/setup" class="card stack"><input type="hidden" name="csrf" value="__PRECSRF__">
{ui.field("setup_token", "Setup token", required=True, help="Printed in the server log at startup, or the value of DL_SETUP_TOKEN.")}
{ui.field("name", "Your name", required=True, autocomplete="name")}
{ui.field("email", "Email", type="email", required=True, autocomplete="username")}
{ui.field("password", "Password", type="password", required=True, autocomplete="new-password", help="At least 10 characters.")}
{ui.field("org_name", "Organization name", "My team", required=True)}
<button class="btn primary" type="submit">Create administrator</button></form></div>"""
        return self.render(req, "Setup", body, 400 if error else 200)

    @route("POST", "/setup", public=True)
    def setup(self, req):
        if not self.needs_setup():
            raise HTTPError(403, "Setup is already complete.")
        if self.throttle.blocked(f"setup:{req.ip}"):
            return self.setup_form(req, "Too many attempts.")
        if not hmac.compare_digest(req.form.get("setup_token", ""), self.setup_token):
            self.throttle.hit(f"setup:{req.ip}")
            return self.setup_form(req, "The setup token is not correct.")
        try:
            uid = core.create_user(self.db, req.form.get("email", ""), req.form.get("name", ""),
                                   auth.hash_password(req.form.get("password", "")), site_admin=True)
            org_name = req.form.get("org_name") or "My team"
            if core.adopt_local_org(self.db, uid, org_name) is None:
                core.create_org(self.db, org_name, uid)
        except core.LedgerError as e:
            return self.setup_form(req, str(e))
        return self.start_session(req, uid)

    @route("GET", "/signup", public=True)
    def signup_form(self, req, error: str = ""):
        invite = req.query.get("invite", "")
        if not (self.cfg.allow_signup or invite):
            raise HTTPError(404, "Sign-up is closed on this server. Ask an administrator for an invitation link.")
        inv_note = ""
        if invite:
            try:
                inv = auth.get_invite(self.db, invite)
                inv_note = f'<p class="card">You were invited to <strong>{h(inv["org_name"])}</strong>.</p>'
            except core.NotFound as e:
                inv_note = f'<div class="flash flash-error" role="alert">{h(e)}</div>'
        err = f'<div class="flash flash-error" role="alert">{h(error)}</div>' if error else ""
        org_field = "" if invite else ui.field("org_name", "Team or organization name", required=True)
        body = f"""<div class="narrow">{ui.page_header("Create an account")}{err}{inv_note}
<form method="post" action="/signup" class="card stack"><input type="hidden" name="csrf" value="__PRECSRF__">
<input type="hidden" name="invite" value="{h(invite)}">
{ui.field("name", "Your name", required=True, autocomplete="name")}
{ui.field("email", "Email", type="email", required=True, autocomplete="username")}
{ui.field("password", "Password", type="password", required=True, autocomplete="new-password", help="At least 10 characters.")}
{org_field}
<button class="btn primary" type="submit">Create account</button></form>
<p>Already have an account? <a href="/login">Sign in</a></p></div>"""
        return self.render(req, "Create account", body, 400 if error else 200)

    @route("POST", "/signup", public=True)
    def signup(self, req):
        invite = req.form.get("invite", "")
        if not (self.cfg.allow_signup or invite):
            raise HTTPError(403, "Sign-up is closed.")
        if self.throttle.blocked(f"signup:{req.ip}"):
            return self.signup_form(req, "Too many sign-ups from this address. Try later.")
        self.throttle.hit(f"signup:{req.ip}")
        try:
            if invite:
                auth.get_invite(self.db, invite)
            uid = core.create_user(self.db, req.form.get("email", ""), req.form.get("name", ""),
                                   auth.hash_password(req.form.get("password", "")))
            if invite:
                auth.accept_invite(self.db, invite, uid)
            else:
                core.create_org(self.db, req.form.get("org_name", ""), uid)
        except core.LedgerError as e:
            return self.signup_form(req, str(e))
        return self.start_session(req, uid)

    @route("GET", "/invite/(?P<token>[A-Za-z0-9_\\-]+)", public=True)
    def invite_page(self, req, token):
        inv = auth.get_invite(self.db, token)
        user = req.state.get("user")
        if not user:
            body = ui.page_header(f"Join {inv['org_name']}")
            body += (f'<div class="card"><p>Create an account to join, or sign in first and open this link again.</p>'
                     f'<p><a class="btn primary" href="/signup?invite={h(token)}">Create account</a> '
                     f'<a class="btn" href="/login?next=/invite/{h(token)}">Sign in</a></p></div>')
            return self.render(req, "Invitation", body)
        body = ui.page_header(f"Join {inv['org_name']}", f"Role: {h(inv['role'])}")
        body += f'<div class="card">{ui.post_button("/invite/" + token, "Accept invitation", req.state["csrf"], cls="btn primary")}</div>'
        return self.render(req, "Invitation", body)

    @route("POST", "/invite/(?P<token>[A-Za-z0-9_\\-]+)")
    def invite_accept(self, req, token):
        org_id = auth.accept_invite(self.db, token, req.state["user"]["id"])
        resp = redirect("/")
        resp.set_cookie("dl_org", str(org_id), secure=self.cfg.secure_cookies)
        return resp

    @route("GET", "/about", public=True)
    def about(self, req):
        body = ui.page_header("How Decision Ledger works")
        body += """<div class="card prose">
<ol>
<li><strong>Capture.</strong> Add a decision by hand, or import a Claude Code or Codex conversation you choose. Imports suggest
candidates using local pattern matching. Sending excerpts to an AI provider is optional and off unless an owner consents.</li>
<li><strong>Review.</strong> A person approves or rejects each item. Suggestions and pending items are never given to agents.
Editing an approved decision sends it back to review, and it stops being given to agents until it is approved again.</li>
<li><strong>Trace.</strong> Each decision keeps its source reference and excerpt. Sources from local transcript files can be
re-checked; manual references and uploaded files are marked as unverified.</li>
<li><strong>Supply.</strong> Claude Code and Codex <code>SessionStart</code> hooks add the approved decisions to the agent's context
at startup, resume, <code>/clear</code> and after compaction. You can also export them to <code>AGENTS.md</code> or
<code>CLAUDE.md</code>.</li>
</ol>
<p>An agent can still ignore or misread a decision. Decision Ledger makes the decisions available; it cannot make an agent follow them.</p>
</div>"""
        return self.render(req, "How it works", body)

    @route("GET", "/self-hosting", public=True)
    def self_hosting(self, req):
        aff = ""
        if self.cfg.hostinger_affiliate_url.startswith("https://"):
            disclosure = self.cfg.affiliate_disclosure or "This is an affiliate link."
            aff = (f'<div class="card aff"><h2>Hosting option</h2><p>If you need a server, Hostinger offers VPS plans that can run the '
                   f'container. <a href="{h(self.cfg.hostinger_affiliate_url)}" rel="sponsored noopener" target="_blank">'
                   f'Hostinger VPS<span class="sr-only"> (opens in a new tab)</span></a></p>'
                   f'<p class="disclosure"><strong>Disclosure:</strong> {h(disclosure)} Decision Ledger is not affiliated with or '
                   f'endorsed by Hostinger. Any VPS that runs Docker works.</p></div>')
        body = ui.page_header("Self-hosting", "Run your own Decision Ledger. No subscription is needed.")
        body += """<div class="card prose"><p>The self-hosted edition is the same program with accounts and team permissions, and no
billing code path. It runs as one container with a SQLite database on a volume.</p>
<pre><code>git clone &lt;your copy of this repository&gt; decision-ledger
cd decision-ledger/deploy
cp .env.example .env    # set DL_BASE_URL, DL_SETUP_TOKEN
docker compose up -d
docker compose logs app  # shows the setup token if you did not set one</code></pre>
<p>Backups: <code>docker compose exec app decision-ledger backup</code>. See the README for updates, restore and TLS.</p></div>""" + aff
        return self.render(req, "Self-hosting", body)

    # ------------------------------------------------------------ projects
    @route("GET", "/")
    def home(self, req):
        a = req.state.get("actor")
        if not a:
            body = ui.page_header("No organization") + '<div class="card"><p>You are not a member of an organization. Ask an administrator for an invitation link.</p></div>'
            return self.render(req, "Projects", body)
        projects = core.list_projects(self.db, a, include_archived=req.query.get("archived") == "1")
        new_btn = ('<a class="btn primary" href="/projects/new">New project</a>' if a.is_org_admin else "")
        body = ui.page_header("Projects", f"{h(req.state['org']['name'])}", new_btn)
        if not projects:
            body += ui.empty_state("No projects yet", "A project holds the decisions for one codebase. Create one, then add decisions or import a conversation.",
                                   new_btn)
        else:
            cards = []
            for p in projects:
                arch = ' <span class="badge badge-rejected">Archived</span>' if p["archived_at"] else ""
                review = (f'<span class="count count-review">{p["to_review"]} to review</span>' if p["to_review"] else
                          '<span class="count">Nothing to review</span>')
                cards.append(f"""<li class="pcard"><a href="/p/{h(p['slug'])}"><h2>{h(p['name'])}{arch}</h2>
<p>{h(p['description']) or '<span class="muted">No description</span>'}</p>
<p class="meta"><span class="count count-ok">{p['approved']} approved</span> {review} <span class="muted">· your role: {h(p['role'])}</span></p></a></li>""")
            body += f'<ul class="pgrid">{"".join(cards)}</ul>'
            body += ('<p><a href="/?archived=1">Show archived projects</a></p>' if req.query.get("archived") != "1"
                     else '<p><a href="/">Hide archived projects</a></p>')
        return self.render(req, "Projects", body)

    @route("GET", "/projects/new")
    def project_new_form(self, req, error=""):
        err = f'<div class="flash flash-error" role="alert">{h(error)}</div>' if error else ""
        body = f"""<div class="narrow">{ui.page_header("New project", crumbs=[("/", "Projects")])}{err}
<form method="post" action="/projects/new" class="card stack">{ui.csrf_field(req.state['csrf'])}
{ui.field("name", "Project name", required=True, maxlength=120)}
{ui.field("description", "Description", textarea=True, rows=3, maxlength=1000)}
<button class="btn primary" type="submit">Create project</button></form></div>"""
        return self.render(req, "New project", body, 400 if error else 200)

    @route("POST", "/projects/new")
    def project_new(self, req):
        try:
            p = core.create_project(self.db, self.actor(req), req.form.get("name", ""), req.form.get("description", ""),
                                    check_limit=self.limit_checker)
        except (core.Invalid, core.LimitReached) as e:
            return self.project_new_form(req, str(e))
        self.flash(req, "ok", f"Created project {p['name']}.")
        return redirect(f"/p/{p['slug']}")

    def _project(self, req, slug):
        return core.get_project(self.db, self.actor(req), slug)

    def _tabs(self, p, active: str, counts: dict) -> str:
        tabs = [("review", "To review", counts["suggested"] + counts["pending"]), ("approved", "Approved", counts["approved"]),
                ("rejected", "Rejected", counts["rejected"]), ("archived", "Archived", counts["archived"]), ("all", "All", None)]
        items = "".join(f'<li><a href="/p/{h(p["slug"])}?view={k}"{" aria-current=page" if k == active else ""}>{t}'
                        f'{f" <span class=tabcount>{n}</span>" if n is not None else ""}</a></li>' for k, t, n in tabs)
        return f'<nav aria-label="Decision views" class="tabs"><ul>{items}</ul></nav>'

    def _project_actions(self, req, p) -> str:
        a = self.actor(req)
        acts = []
        if core.can(self.db, a, p, "create"):
            acts.append(f'<a class="btn primary" href="/p/{h(p["slug"])}/new">New decision</a>')
        if core.can(self.db, a, p, "import"):
            acts.append(f'<a class="btn" href="/p/{h(p["slug"])}/import">Import conversation</a>')
        acts.append(f'<a class="btn" href="/p/{h(p["slug"])}/agents">Connect agents</a>')
        if core.can(self.db, a, p, "manage"):
            acts.append(f'<a class="btn" href="/p/{h(p["slug"])}/settings">Settings</a>')
        return "".join(acts)

    @route("GET", "/p/(?P<slug>[a-z0-9\\-]+)")
    def project_page(self, req, slug):
        a = self.actor(req)
        p = self._project(req, slug)
        view = req.query.get("view", "review")
        q = req.query.get("q", "")
        c = core.counts(self.db, a, p)
        if view == "review" and not q and c["suggested"] + c["pending"] == 0 and c["approved"]:
            view = "approved"
        status = {"approved": "approved", "rejected": "rejected"}.get(view)
        rows = core.list_decisions(self.db, a, p, status=status, q=q, archived=(view == "archived"))
        if view == "review":
            rows = [r for r in rows if r["status"] in ("suggested", "pending")]
        can_review = core.can(self.db, a, p, "review")
        arch = '<div class="flash flash-warn" role="status">This project is archived. Its decisions are not given to agents.</div>' if p["archived_at"] else ""
        body = ui.page_header(p["name"], h(p["description"]), self._project_actions(req, p), crumbs=[("/", "Projects")]) + arch
        body += self._tabs(p, view, c)
        body += f"""<form method="get" action="/p/{h(p['slug'])}" class="search" role="search">
<input type="hidden" name="view" value="{h(view)}"><label for="q" class="sr-only">Search decisions</label>
<input id="q" name="q" type="search" value="{h(q)}" placeholder="Search text, sources and excerpts">
<button class="btn" type="submit">Search</button>{f'<a class="btn ghost" href="/p/{h(p["slug"])}?view={h(view)}">Clear</a>' if q else ''}</form>"""
        if not rows:
            msg = {"review": "Nothing is waiting for review.", "approved": "No approved decisions yet. Approved decisions are what agents receive."}.get(view, "No decisions here.")
            if q:
                msg = "No decisions match your search."
            body += ui.empty_state("Nothing here", h(msg))
        else:
            items = []
            reviewable = [r for r in rows if r["status"] in ("suggested", "pending") and not r["archived_at"]] if can_review else []
            reviewable_ids = {r["id"] for r in reviewable}
            if reviewable:
                back = f"/p/{p['slug']}?view={view}" + (f"&q={urllib.parse.quote(q)}" if q else "")
                all_ids = ",".join(str(r["id"]) for r in reviewable)
                body += f"""<form id="bulk" method="post" action="/p/{h(p['slug'])}/bulk" class="bulkbar" aria-label="Review several at once">
{ui.csrf_field(req.state['csrf'])}<input type="hidden" name="back" value="{h(back)}"><input type="hidden" name="shown" value="{h(all_ids)}">
<label class="check"><input type="checkbox" data-select-all="bulk"> Select all</label> <span class="muted" data-selected-count aria-live="polite"></span>
<button class="btn small ok" type="submit" name="action" value="approve">Approve selected</button>
<button class="btn small" type="submit" name="action" value="reject">Reject selected</button>
<button class="btn small ghost" type="submit" name="action" value="reject-shown" data-confirm="Reject all {len(reviewable)} shown? Rejected items are not suggested again, and you can still approve them later from the Rejected tab.">Reject all {len(reviewable)} shown</button>
</form>"""
            for r in rows:
                verifs = (r["verifications"] or "").split(",")
                worst = next((v for v in ("changed", "unavailable", "unverifiable", "verified") if v in verifs), "unverifiable")
                acts = ""
                if can_review and r["status"] in ("suggested", "pending") and not r["archived_at"]:
                    acts = (ui.post_button(f"/d/{r['id']}/approve", "Approve", req.state["csrf"], cls="btn small ok",
                                           extra={"back": f"/p/{p['slug']}?view={view}"}, aria=f"Approve decision {r['id']}") +
                            ui.post_button(f"/d/{r['id']}/reject", "Reject", req.state["csrf"], cls="btn small",
                                           extra={"back": f"/p/{p['slug']}?view={view}"}, aria=f"Reject decision {r['id']}"))
                origin = {"import_heuristic": "Detected in import", "import_ai": "AI suggestion", "legacy": "Migrated from v1",
                          "sync": "Synced", "manual": "Added by hand"}.get(r["origin"], r["origin"])
                sel = (f'<input class="dsel" type="checkbox" name="ids" value="{r["id"]}" form="bulk" aria-label="Select decision {r["id"]}">'
                       if r["id"] in reviewable_ids else "")
                items.append(f"""<li class="dcard status-{h(r['status'])}">{sel}
<div class="dmain"><p class="dmeta">{ui.badge(r['status'])} {ui.injected_note(r)} {ui.verif_badge(worst)} <span class="muted">{h(origin)} · #{r['id']} rev {r['revision']} · updated {ui.day(r['updated_at'])}</span></p>
<p class="dtext"><a href="/d/{r['id']}">{h(r['text'])}</a></p></div>
<div class="dact">{acts}<a class="btn small ghost" href="/d/{r['id']}">Details<span class="sr-only"> for decision {r['id']}</span></a></div></li>""")
            body += f'<ul class="dlist">{"".join(items)}</ul>'
        return self.render(req, p["name"], body)

    @route("GET", "/p/(?P<slug>[a-z0-9\\-]+)/new")
    def decision_new_form(self, req, slug, error="", values=None):
        p = self._project(req, slug)
        core.require(self.db, self.actor(req), p, "create")
        v = values or {}
        err = f'<div class="flash flash-error" role="alert">{h(error)}</div>' if error else ""
        body = f"""<div class="narrow">{ui.page_header("New decision", "It will wait for review before agents receive it.", crumbs=[("/", "Projects"), (f"/p/{p['slug']}", p['name'])])}{err}
<form method="post" action="/p/{h(p['slug'])}/new" class="card stack">{ui.csrf_field(req.state['csrf'])}
{ui.field("text", "Decision", v.get("text", ""), textarea=True, required=True, maxlength=4000, help="One clear statement, e.g. “Use PostgreSQL 16 for the main database.”")}
{ui.field("rationale", "Rationale (optional)", v.get("rationale", ""), textarea=True, rows=3, maxlength=4000)}
{ui.field("source", "Source reference", v.get("source", ""), required=True, maxlength=500, help="Where it was decided, e.g. “Claude Code session 2026-12-19, message 42” or a ticket link. It is shown as unverified because it is typed by hand.")}
{ui.field("excerpt", "Source excerpt (optional)", v.get("excerpt", ""), textarea=True, rows=3, maxlength=2000, help="Paste the exact words. Secrets and email addresses are redacted before saving.")}
<button class="btn primary" type="submit">Add for review</button></form></div>"""
        return self.render(req, "New decision", body, 400 if error else 200)

    @route("POST", "/p/(?P<slug>[a-z0-9\\-]+)/new")
    def decision_new(self, req, slug):
        from ..redact import redact
        p = self._project(req, slug)
        f = req.form
        try:
            did = core.create_decision(self.db, self.actor(req), p, f.get("text", ""), rationale=f.get("rationale", ""),
                                       source={"label": f.get("source", ""), "excerpt": redact(f.get("excerpt", ""))[0]})
        except core.Invalid as e:
            return self.decision_new_form(req, slug, str(e), f)
        self.flash(req, "ok", "Decision added. It is pending review.")
        return redirect(f"/d/{did}")

    # ------------------------------------------------------------ decision detail
    @route("GET", "/d/(?P<did>[0-9]+)")
    def decision_page(self, req, did):
        a = self.actor(req)
        d = core.get_decision(self.db, a, int(did))
        p = d["project"]
        csrf = req.state["csrf"]
        acts = []
        if core.can(self.db, a, p, "review") and not d["archived_at"]:
            if d["status"] != "approved":
                acts.append(ui.post_button(f"/d/{d['id']}/approve", "Approve", csrf, cls="btn ok"))
            if d["status"] != "rejected":
                acts.append(ui.post_button(f"/d/{d['id']}/reject", "Reject", csrf, cls="btn"))
        if core.can(self.db, a, p, "edit"):
            acts.append(f'<a class="btn" href="/d/{d["id"]}/edit">Edit</a>')
        if core.can(self.db, a, p, "archive"):
            acts.append(ui.post_button(f"/d/{d['id']}/{'unarchive' if d['archived_at'] else 'archive'}",
                                       "Unarchive" if d["archived_at"] else "Archive", csrf, cls="btn"))
        if core.can(self.db, a, p, "delete"):
            acts.append(f'<a class="btn danger" href="/d/{d["id"]}/delete">Delete</a>')
        if d["status"] == "approved" and not d["archived_at"]:
            state = (f'<div class="flash flash-ok" role="status">Approved by {h(d["approved_by_name"] or "a reviewer")} on '
                     f'{ui.when(d["approved_at"])}. Agents connected to this project receive it.</div>')
        elif d["archived_at"]:
            state = '<div class="flash flash-warn" role="status">Archived. Agents do not receive archived decisions.</div>'
        elif d["status"] == "suggested":
            state = '<div class="flash flash-warn" role="status">Suggestion from an import. Not reviewed by a person yet; agents do not receive it.</div>'
        elif d["status"] == "pending":
            state = '<div class="flash flash-warn" role="status">Pending review. Agents do not receive it until it is approved.</div>'
        else:
            state = '<div class="flash flash-info" role="status">Rejected. Agents do not receive it.</div>'
        srcs = []
        for s in d["sources"]:
            loc = s["locator"]
            loc_bits = []
            if loc.get("path"):
                loc_bits.append(f'File: <code>{h(loc["path"])}</code>')
            elif loc.get("filename"):
                loc_bits.append(f'Uploaded file: <code>{h(loc["filename"])}</code> (not kept)')
            for k, label in (("line", "Line"), ("message_id", "Message id"), ("session_id", "Session"), ("legacy_id", "v1 decision id")):
                if loc.get(k):
                    loc_bits.append(f"{label}: <code>{h(loc[k])}</code>")
            if loc.get("file_sha256"):
                loc_bits.append(f'File SHA-256: <code class="hash">{h(loc["file_sha256"][:16])}…</code>')
            recheck = ""
            if s["kind"] in ("claude_code", "codex", "text") and loc.get("path") and core.can(self.db, a, p, "read"):
                recheck = ui.post_button(f"/sources/{s['id']}/verify", "Re-check source", csrf, cls="btn small")
            excerpt = f'<blockquote class="excerpt">{h(s["excerpt"])}</blockquote>' if s["excerpt"] else '<p class="muted">No excerpt recorded.</p>'
            srcs.append(f"""<li class="source"><p><strong>{h(s['label'])}</strong></p>
<p>{ui.verif_badge(s['verification'])} <span class="muted">{h(s['verification_note'])}{(' Checked ' + ui.when(s['verified_at'])) if s['verified_at'] else ''}</span></p>
<p class="loc">{' · '.join(loc_bits)}</p>{excerpt}{recheck}</li>""")
        revs = "".join(f"""<li><span class="muted">{ui.when(r['changed_at'])}</span> · rev {r['revision']} · {ui.badge(r['status'])} · {h(r['changed_by_name'] or 'system')}
{f'<span class="muted">— {h(r["note"])}</span>' if r['note'] else ''}<details><summary>Text at this point</summary><p>{h(r['text'])}</p></details></li>"""
                       for r in d["revisions"])
        body = ui.page_header(f"Decision #{d['id']}", f"{ui.badge(d['status'])} {ui.injected_note(d)} revision {d['revision']}",
                              "".join(acts), crumbs=[("/", "Projects"), (f"/p/{p['slug']}", p["name"])])
        body += state
        body += f'<section class="card" aria-labelledby="dtext-h"><h2 id="dtext-h" class="sr-only">Decision text</h2><p class="bigtext">{h(d["text"])}</p>'
        if d["rationale"]:
            body += f'<p class="rationale"><strong>Rationale:</strong> {h(d["rationale"])}</p>'
        body += f'<p class="muted">Created {ui.when(d["created_at"])} by {h(d["created_by_name"] or "unknown")}</p></section>'
        body += f'<section class="card" aria-labelledby="src-h"><h2 id="src-h">Sources</h2><ul class="sources">{"".join(srcs)}</ul></section>'
        body += f'<section class="card" aria-labelledby="hist-h"><h2 id="hist-h">History</h2><ul class="history">{revs}</ul></section>'
        return self.render(req, f"Decision #{d['id']}", body)

    def _back(self, req, default: str) -> str:
        b = req.form.get("back", "")
        return b if b.startswith("/") and not b.startswith("//") else default

    @route("POST", "/p/(?P<slug>[a-z0-9\\-]+)/bulk")
    def decision_bulk(self, req, slug):
        a = self.actor(req)
        p = self._project(req, slug)
        core.require(self.db, a, p, "review")
        action = req.form.get("action", "")
        raw = req.form.get("shown", "").split(",") if action == "reject-shown" else req.form_list("ids")
        ids = [int(x) for x in raw if x.strip().isdigit()][:1000]
        back = self._back(req, f"/p/{slug}")
        if action not in ("approve", "reject", "reject-shown"):
            raise HTTPError(400, "Unknown action.")
        if not ids:
            self.flash(req, "info", "Nothing selected.")
            return redirect(back)
        marks = ",".join("?" * len(ids))
        valid = [r["id"] for r in self.db.execute(
            f"SELECT id FROM decisions WHERE project_id=? AND id IN ({marks}) AND status IN ('suggested','pending') AND archived_at IS NULL",
            (p["id"], *ids))]
        done, failed = 0, []
        for did in valid:
            try:
                core.review_decision(self.db, a, did, action == "approve", note="Reviewed in bulk")
                done += 1
            except core.LedgerError as e:
                failed.append(f"#{did}: {e}")
        verb = "approved — agents will receive them" if action == "approve" else "rejected"
        self.flash(req, "ok", f"{done} decision(s) {verb}.")
        if failed:
            self.flash(req, "error", "Not changed: " + "; ".join(failed[:5]) + (" …" if len(failed) > 5 else ""))
        return redirect(back)

    @route("POST", "/d/(?P<did>[0-9]+)/(?P<action>approve|reject)")
    def decision_review(self, req, did, action):
        core.review_decision(self.db, self.actor(req), int(did), action == "approve", note=req.form.get("note", ""))
        self.flash(req, "ok", f"Decision #{did} {'approved — agents will receive it' if action == 'approve' else 'rejected'}.")
        return redirect(self._back(req, f"/d/{did}"))

    @route("POST", "/d/(?P<did>[0-9]+)/(?P<action>archive|unarchive)")
    def decision_archive(self, req, did, action):
        core.set_archived(self.db, self.actor(req), int(did), action == "archive")
        self.flash(req, "ok", f"Decision #{did} {action}d.")
        return redirect(f"/d/{did}")

    @route("GET", "/d/(?P<did>[0-9]+)/edit")
    def decision_edit_form(self, req, did, error=""):
        a = self.actor(req)
        d = core.get_decision(self.db, a, int(did))
        core.require(self.db, a, d["project"], "edit")
        warn = ('<div class="flash flash-warn" role="status">This decision is approved. Saving a change sends it back to review, '
                'and agents stop receiving it until it is approved again.</div>') if d["status"] == "approved" else ""
        err = f'<div class="flash flash-error" role="alert">{h(error)}</div>' if error else ""
        body = f"""<div class="narrow">{ui.page_header(f"Edit decision #{d['id']}", crumbs=[("/", "Projects"), (f"/p/{d['project']['slug']}", d['project']['name']), (f"/d/{d['id']}", f"#{d['id']}")])}{warn}{err}
<form method="post" action="/d/{d['id']}/edit" class="card stack">{ui.csrf_field(req.state['csrf'])}
{ui.field("text", "Decision", d['text'], textarea=True, required=True, maxlength=4000)}
{ui.field("rationale", "Rationale", d['rationale'], textarea=True, rows=3, maxlength=4000)}
{ui.field("source", "Add a source reference (optional)", "", maxlength=500, help="Existing sources are kept.")}
{ui.field("note", "Change note (optional)", "", maxlength=300)}
<button class="btn primary" type="submit">Save and send to review</button> <a class="btn ghost" href="/d/{d['id']}">Cancel</a></form></div>"""
        return self.render(req, "Edit decision", body, 400 if error else 200)

    @route("POST", "/d/(?P<did>[0-9]+)/edit")
    def decision_edit(self, req, did):
        f = req.form
        try:
            core.edit_decision(self.db, self.actor(req), int(did), text=f.get("text"), rationale=f.get("rationale", ""),
                               source={"label": f["source"]} if f.get("source", "").strip() else None, note=f.get("note", ""))
        except core.Invalid as e:
            return self.decision_edit_form(req, did, str(e))
        self.flash(req, "ok", "Saved. The decision is pending review.")
        return redirect(f"/d/{did}")

    @route("GET", "/d/(?P<did>[0-9]+)/delete")
    def decision_delete_form(self, req, did):
        a = self.actor(req)
        d = core.get_decision(self.db, a, int(did))
        core.require(self.db, a, d["project"], "delete")
        body = f"""<div class="narrow">{ui.page_header(f"Delete decision #{d['id']}?")}
<div class="card stack"><p>This permanently removes the decision, its sources, excerpts and history. It cannot be undone.
To keep a record without sending it to agents, archive it instead.</p><blockquote>{h(d['text'])}</blockquote>
<div class="row">{ui.post_button(f"/d/{d['id']}/delete", "Delete permanently", req.state['csrf'], cls="btn danger")}
{ui.post_button(f"/d/{d['id']}/archive", "Archive instead", req.state['csrf'], cls="btn")}
<a class="btn ghost" href="/d/{d['id']}">Cancel</a></div></div></div>"""
        return self.render(req, "Delete decision", body)

    @route("POST", "/d/(?P<did>[0-9]+)/delete")
    def decision_delete(self, req, did):
        a = self.actor(req)
        d = core.get_decision(self.db, a, int(did))
        core.delete_decision(self.db, a, int(did))
        self.flash(req, "ok", f"Decision #{did} deleted.")
        return redirect(f"/p/{d['project']['slug']}")

    @route("POST", "/sources/(?P<sid>[0-9]+)/verify")
    def source_verify(self, req, sid):
        a = self.actor(req)
        r = core.verify_source(self.db, a, int(sid))
        s = self.db.execute("SELECT decision_id FROM decision_sources WHERE id=?", (int(sid),)).fetchone()
        self.flash(req, "ok" if r["verification"] == "verified" else "warn", f"Source check: {r['note']}")
        return redirect(f"/d/{s['decision_id']}")

    # ------------------------------------------------------------ import
    def _ai_state(self, a, p) -> tuple[bool, str]:
        if not self.cfg.ai_available:
            return False, "AI processing is turned off on this server."
        org = self.db.execute("SELECT ai_consent_at FROM orgs WHERE id=?", (a.org_id,)).fetchone()
        if not org["ai_consent_at"]:
            return False, "An organization owner has not consented to external AI processing."
        if not p["ai_enabled"]:
            return False, "AI processing is turned off in this project's settings."
        return True, ""

    @route("GET", "/p/(?P<slug>[a-z0-9\\-]+)/import")
    def import_form(self, req, slug, result_html=""):
        a = self.actor(req)
        p = self._project(req, slug)
        core.require(self.db, a, p, "import")
        ai_ok, ai_why = self._ai_state(a, p)
        ai_box = ui.checkbox("use_ai", "Use AI to find candidates (sends redacted excerpts to the Claude API)", False,
                             help=h(ai_why) if not ai_ok else "Only redacted user messages (and assistant messages if selected) are sent.",
                             disabled=not ai_ok)
        body = ui.page_header("Import a conversation", "Find candidate decisions in a transcript you choose.",
                              crumbs=[("/", "Projects"), (f"/p/{p['slug']}", p["name"])])
        body += result_html
        body += f"""<div class="grid2"><form method="post" action="/p/{h(p['slug'])}/import" enctype="multipart/form-data" class="card stack">
{ui.csrf_field(req.state['csrf'])}
<div class="field"><label for="f-file">Transcript file <span class="req" aria-hidden="true">*</span></label>
<input id="f-file" name="file" type="file" required accept=".jsonl,.json,.txt,.md" aria-describedby="f-file-help">
<p class="help" id="f-file-help">Claude Code: <code>~/.claude/projects/&lt;folder&gt;/&lt;session&gt;.jsonl</code>.
Codex: <code>~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl</code>. Plain text with “User:” / “Assistant:” lines also works.
Limit {self.cfg.max_upload_mb} MB.</p></div>
{ui.select("format", "Format", [("auto", "Detect automatically"), ("claude_code", "Claude Code JSONL"), ("codex", "Codex JSONL"), ("text", "Plain text")], "auto")}
{ui.checkbox("include_assistant", "Also scan the agent's messages", False, help="By default only your own messages are scanned, since decisions and corrections usually come from you.")}
{ai_box}
<button class="btn primary" type="submit">Scan for decisions</button></form>
<aside class="card prose" aria-labelledby="priv-h"><h2 id="priv-h">What happens to the file</h2>
<ul><li>It is read in memory on this server and not saved.</li>
<li>Only messages that look like decisions become <em>suggestions</em>, with a short excerpt.</li>
<li>API keys, tokens, passwords, private keys, card numbers and email addresses are redacted from suggestions and excerpts.</li>
<li>Suggestions are not given to agents until a person approves them.</li>
<li>Without the AI option, nothing leaves this server.</li></ul>
<p>Prefer the command line for local files: <code>decision-ledger import FILE --project {h(p['slug'])}</code>. It also records the file path so the source can be re-checked later.</p></aside></div>"""
        return self.render(req, "Import", body)

    @route("POST", "/p/(?P<slug>[a-z0-9\\-]+)/import")
    def import_post(self, req, slug):
        a = self.actor(req)
        p = self._project(req, slug)
        f = req.files.get("file") if req.form is not None else None
        if not f or not f.data:
            raise HTTPError(400, "Choose a transcript file to import.")
        fmt = req.form.get("format", "auto")
        if fmt not in ("auto", *importers.KINDS):
            raise HTTPError(400, "Unknown format.")
        r = importers.import_transcript(self.db, a, p, f.data, kind=fmt, filename=Path(f.filename or "upload").name[:120],
                                        include_assistant=req.form.get("include_assistant") == "1",
                                        use_ai=req.form.get("use_ai") == "1", cfg=self.cfg)
        msg = (f"Scanned {r['messages']} messages ({r['kind'].replace('_', ' ')}). {len(r['created'])} suggestion(s) added for review."
               + (f" {r['duplicates_skipped']} duplicate(s) skipped." if r["duplicates_skipped"] else "")
               + (f" Redacted: {', '.join(r['redacted'])}." if r["redacted"] else ""))
        self.flash(req, "ok", msg)
        return redirect(f"/p/{p['slug']}?view=review")

    # ------------------------------------------------------------ agents
    @route("GET", "/p/(?P<slug>[a-z0-9\\-]+)/agents")
    def agents_page(self, req, slug, new_token=""):
        a = self.actor(req)
        p = self._project(req, slug)
        payload = core.context_payload(self.db, a, p)
        text = core.render_context(payload, footer_cmd=f"decision-ledger export --project {p['slug']}")
        base = self.cfg.base_url or f"{req.scheme}://{req.host}"
        tok = ""
        if new_token:
            tok = (f'<div class="flash flash-ok" role="status"><p>New read-only token (shown once):</p>'
                   f'<p><code class="token" data-copy>{h(new_token)}</code></p></div>')
        if self.cfg.edition == "local":
            capture = ("on: finished sessions in linked folders add suggestions here" if p["auto_capture"]
                       else "off for this project")
            setup = f"""<ol class="steps"><li>Open a terminal in the code folder you work on with Claude Code or Codex, and run:
<pre><code>decision-ledger setup --name "{h(p['name'])}"</code></pre>
This connects the folder to this project, adds the hooks for every agent found on this computer, and turns on suggestions
from finished sessions. Add <code>--no-capture</code> to leave suggestions off.</li>
<li>Start a new agent session in that folder. It begins with the approved decisions below.</li>
<li>Check what agents will receive, and recent hook runs: <pre><code>decision-ledger context
decision-ledger doctor</code></pre></li></ol>
<p class="muted">Suggestions from finished sessions are {h(capture)}. Change this in <a href="/p/{h(p['slug'])}/settings">Settings</a>.</p>"""
        else:
            setup = f"""<ol class="steps"><li>Create a read-only API token for this project:
{ui.post_button(f"/p/{p['slug']}/tokens", "Create read-only token", req.state['csrf'], cls="btn small")}</li>
<li>On each developer machine, install the command-line tool and run in the project folder:
<pre><code>decision-ledger login --server {h(base)}
decision-ledger link {h(p['slug'])} --server {h(base)}
decision-ledger install claude
decision-ledger install codex</code></pre></li>
<li>The hook fetches approved decisions at each session start and after compaction. If the server is unreachable it uses the last
cached copy and says so. <code>decision-ledger sync pull</code> refreshes the cache.</li></ol>"""
        body = ui.page_header("Connect agents", "Give approved decisions to Claude Code and Codex.",
                              crumbs=[("/", "Projects"), (f"/p/{p['slug']}", p["name"])])
        body += tok
        body += f"""<section class="card prose" aria-labelledby="how-h"><h2 id="how-h">Automatic: session hooks</h2>
<p>Both agents document a <code>SessionStart</code> hook. Decision Ledger's hook runs at startup, resume, <code>/clear</code> and after
context compaction, and adds the text below to the agent's context. Claude Code limits hook context to 10,000 characters;
Decision Ledger keeps within that and lists how many decisions were left out. Agents may still not follow a decision.</p>{setup}</section>
<section class="card" aria-labelledby="prev-h"><h2 id="prev-h">Exactly what agents receive now</h2>
<p class="muted">{len(payload['decisions'])} approved decision(s) · {len(text):,} of {core.CONTEXT_CHAR_LIMIT:,} characters</p>
<pre class="preview" tabindex="0" aria-label="Context preview">{h(text)}</pre>
<p><button class="btn small" type="button" data-copy-target=".preview">Copy</button></p></section>
<section class="card prose" aria-labelledby="man-h"><h2 id="man-h">Manual: export or reload</h2>
<p>If hooks are unavailable (for example an older agent version, a Codex folder that is not trusted, or a managed policy that allows
only administrator hooks), use one of these:</p>
<p><a class="btn small" href="/p/{h(p['slug'])}/export.md" download>Download as Markdown</a>
<a class="btn small" href="/p/{h(p['slug'])}/export.json" download>Download JSON</a></p>
<ul><li>Write them into <code>AGENTS.md</code> (Codex) or <code>CLAUDE.md</code> (Claude Code):
<code>decision-ledger write-context AGENTS.md</code>. Run it again after approving changes.</li>
<li>Mid-session, paste the Markdown or ask the agent to read the exported file.</li></ul></section>"""
        return self.render(req, "Connect agents", body)

    @route("POST", "/p/(?P<slug>[a-z0-9\\-]+)/tokens")
    def project_token(self, req, slug):
        a = self.actor(req)
        p = self._project(req, slug)
        raw = core.create_api_token(self.db, a, f"Agent hook for {p['slug']}", "read", p)
        return self.agents_page(req, slug, new_token=raw)

    @route("GET", "/p/(?P<slug>[a-z0-9\\-]+)/export\\.(?P<fmt>md|json)")
    def project_export(self, req, slug, fmt):
        a = self.actor(req)
        p = self._project(req, slug)
        payload = core.context_payload(self.db, a, p)
        if fmt == "json":
            resp = Response(json.dumps(payload, indent=2), 200, "application/json")
        else:
            text = "# Approved project decisions\n\n" + core.render_context(payload, limit=10 ** 9)
            resp = Response(text, 200, "text/markdown; charset=utf-8")
        resp.headers.append(("Content-Disposition", f'attachment; filename="{p["slug"]}-decisions.{fmt}"'))
        return resp

    # ------------------------------------------------------------ project settings
    @route("GET", "/p/(?P<slug>[a-z0-9\\-]+)/settings")
    def project_settings_page(self, req, slug, error=""):
        a = self.actor(req)
        p = self._project(req, slug)
        core.require(self.db, a, p, "manage")
        org = self.db.execute("SELECT ai_consent_at FROM orgs WHERE id=?", (a.org_id,)).fetchone()
        ai_help = ("Lets importers send redacted excerpts to the Claude API." if org["ai_consent_at"] else
                   "Requires an organization owner to record consent first (Organization page).")
        if not self.cfg.ai_available:
            ai_help = "AI processing is turned off on this server (DL_AI_ENABLED)."
        err = f'<div class="flash flash-error" role="alert">{h(error)}</div>' if error else ""
        csrf = req.state["csrf"]
        members = ""
        if self.cfg.multi_user:
            rows = core.project_members(self.db, a, p)
            trs = []
            for m in rows:
                if m["org_role"] in ("owner", "admin"):
                    ctl = f'<span class="muted">Maintainer (organization {h(m["org_role"])})</span>'
                else:
                    opts = [("", "No access")] + [(r, r.capitalize()) for r in core.PROJECT_ROLES]
                    sel = "".join(f'<option value="{v}"{" selected" if (m["project_role"] or "") == v else ""}>{t}</option>' for v, t in opts)
                    ctl = (f'<form method="post" action="/p/{h(p["slug"])}/members" class="inline">{ui.csrf_field(csrf)}'
                           f'<input type="hidden" name="user_id" value="{m["id"]}"><label class="sr-only" for="role-{m["id"]}">Role for {h(m["name"])}</label>'
                           f'<select id="role-{m["id"]}" name="role">{sel}</select> <button class="btn small">Save</button></form>')
                trs.append(f'<tr><td>{h(m["name"])}<br><span class="muted">{h(m["email"])}</span></td><td>{ctl}</td></tr>')
            members = f"""<section class="card" aria-labelledby="mem-h"><h2 id="mem-h">Members</h2>
<p class="muted">Viewers read. Contributors add, edit and import. Reviewers also approve, reject and archive. Maintainers also delete and manage settings.</p>
<div class="tablewrap"><table><thead><tr><th scope="col">Person</th><th scope="col">Project role</th></tr></thead><tbody>{''.join(trs)}</tbody></table></div></section>"""
        body = ui.page_header("Project settings", crumbs=[("/", "Projects"), (f"/p/{p['slug']}", p["name"])]) + err
        body += f"""<form method="post" action="/p/{h(p['slug'])}/settings" class="card stack">{ui.csrf_field(csrf)}
{ui.field("name", "Name", p['name'], required=True, maxlength=120)}
{ui.field("description", "Description", p['description'], textarea=True, rows=3, maxlength=1000)}
{ui.checkbox("require_distinct_reviewer", "Require a different person to approve than the one who last edited", bool(p['require_distinct_reviewer']))}
{ui.field("retention_days", "Delete unreviewed suggestions and rejected decisions after (days)", str(p['retention_days'] or ''), type="number", attrs='min="1" inputmode="numeric"', help="Leave blank to keep them until someone acts.")}
{ui.checkbox("auto_capture", "Suggest decisions from finished Claude Code and Codex sessions", bool(p['auto_capture']), help="In folders linked to this project, when a session ends or is compacted, its conversation is scanned on this computer and sentences that look like decisions are added as suggestions. Nothing is sent anywhere, and nothing reaches an agent until someone approves it. Works for folders linked to a ledger on the same computer.")}
{ui.checkbox("ai_enabled", "Allow AI-assisted import for this project", bool(p['ai_enabled']), help=h(ai_help), disabled=not (self.cfg.ai_available and org['ai_consent_at']))}
<button class="btn primary" type="submit">Save settings</button></form>{members}
<section class="card stack" aria-labelledby="danger-h"><h2 id="danger-h">Archive or delete</h2>
<p>Archiving hides the project and stops agents receiving its decisions. Deleting removes all its decisions and history permanently.</p>
<div class="row">{ui.post_button(f"/p/{p['slug']}/{'unarchive' if p['archived_at'] else 'archive'}", "Unarchive project" if p['archived_at'] else "Archive project", csrf)}
{f'<a class="btn danger" href="/p/{h(p["slug"])}/delete">Delete project…</a>' if a.is_org_admin else ''}</div></section>"""
        return self.render(req, "Project settings", body, 400 if error else 200)

    @route("POST", "/p/(?P<slug>[a-z0-9\\-]+)/settings")
    def project_settings(self, req, slug):
        a = self.actor(req)
        p = self._project(req, slug)
        f = req.form
        ret = f.get("retention_days", "").strip()
        fields = {"name": f.get("name", p["name"]).strip() or p["name"], "description": f.get("description", ""),
                  "require_distinct_reviewer": int(f.get("require_distinct_reviewer") == "1"),
                  "auto_capture": int(f.get("auto_capture") == "1"),
                  "retention_days": int(ret) if ret.isdigit() else None}
        if self.cfg.ai_available:
            fields["ai_enabled"] = int(f.get("ai_enabled") == "1")
        try:
            core.update_project_settings(self.db, a, p, **fields)
        except core.LedgerError as e:
            return self.project_settings_page(req, slug, str(e))
        self.flash(req, "ok", "Settings saved.")
        return redirect(f"/p/{slug}/settings")

    @route("POST", "/p/(?P<slug>[a-z0-9\\-]+)/members")
    def project_member(self, req, slug):
        a = self.actor(req)
        p = self._project(req, slug)
        core.set_project_member(self.db, a, p, int(req.form.get("user_id", 0)), req.form.get("role") or None)
        self.flash(req, "ok", "Member role saved.")
        return redirect(f"/p/{slug}/settings")

    @route("POST", "/p/(?P<slug>[a-z0-9\\-]+)/(?P<action>archive|unarchive)")
    def project_archive(self, req, slug, action):
        a = self.actor(req)
        core.set_project_archived(self.db, a, self._project(req, slug), action == "archive")
        self.flash(req, "ok", f"Project {action}d.")
        return redirect(f"/p/{slug}")

    @route("GET", "/p/(?P<slug>[a-z0-9\\-]+)/delete")
    def project_delete_form(self, req, slug):
        p = self._project(req, slug)
        body = f"""<div class="narrow">{ui.page_header(f"Delete {p['name']}?")}<div class="card stack">
<p>All decisions, sources, excerpts, history and API tokens of this project are deleted permanently. This cannot be undone.</p>
<form method="post" action="/p/{h(p['slug'])}/delete" class="stack">{ui.csrf_field(req.state['csrf'])}
{ui.field("confirm", f"Type the project slug ({p['slug']}) to confirm", required=True, autocomplete="off")}
<div class="row"><button class="btn danger" type="submit">Delete permanently</button> <a class="btn ghost" href="/p/{h(p['slug'])}/settings">Cancel</a></div></form></div></div>"""
        return self.render(req, "Delete project", body)

    @route("POST", "/p/(?P<slug>[a-z0-9\\-]+)/delete")
    def project_delete(self, req, slug):
        p = self._project(req, slug)
        if req.form.get("confirm", "").strip() != p["slug"]:
            raise HTTPError(400, "The confirmation did not match the project slug. Nothing was deleted.")
        core.delete_project(self.db, self.actor(req), p)
        self.flash(req, "ok", f"Project {p['name']} deleted.")
        return redirect("/")

    # ------------------------------------------------------------ organization
    @route("POST", "/org/switch")
    def org_switch(self, req):
        oid = req.form.get("org_id", "")
        if not any(str(o["id"]) == oid for o in req.state.get("orgs") or []):
            raise HTTPError(404)
        resp = redirect("/")
        resp.set_cookie("dl_org", oid, secure=self.cfg.secure_cookies)
        return resp

    @route("GET", "/org")
    def org_page(self, req, invite_link=""):
        if not self.cfg.multi_user:
            raise HTTPError(404)
        a = self.actor(req)
        org = self.db.execute("SELECT * FROM orgs WHERE id=?", (a.org_id,)).fetchone()
        csrf = req.state["csrf"]
        members = self.db.execute("""SELECT u.id,u.name,u.email,m.role FROM memberships m JOIN users u ON u.id=m.user_id
                                     WHERE m.org_id=? ORDER BY u.name""", (a.org_id,)).fetchall()
        rows = []
        for m in members:
            ctl = h(m["role"])
            if a.is_org_admin and m["id"] != a.user_id:
                roles = ["member", "admin"] + (["owner"] if a.org_role == "owner" else [])
                sel = "".join(f'<option{" selected" if m["role"] == r else ""}>{r}</option>' for r in roles)
                ctl = (f'<form method="post" action="/org/members" class="inline">{ui.csrf_field(csrf)}<input type="hidden" name="user_id" value="{m["id"]}">'
                       f'<label class="sr-only" for="orole-{m["id"]}">Role for {h(m["name"])}</label><select id="orole-{m["id"]}" name="role">{sel}</select> '
                       f'<button class="btn small">Save</button></form> '
                       + ui.post_button("/org/members", "Remove", csrf, cls="btn small danger", extra={"user_id": m["id"], "role": ""},
                                        aria=f"Remove {m['name']}"))
            rows.append(f'<tr><td>{h(m["name"])}</td><td>{h(m["email"])}</td><td>{ctl}</td></tr>')
        inv = ""
        if invite_link:
            inv = (f'<div class="flash flash-ok" role="status"><p>Invitation link (valid 7 days, shown once). Send it to the person yourself; '
                   f'Decision Ledger does not send email.</p><p><code class="token" data-copy>{h(invite_link)}</code></p></div>')
        body = ui.page_header(org["name"], f"Your role: {h(a.org_role)}") + inv
        body += f"""<section class="card" aria-labelledby="om-h"><h2 id="om-h">Members</h2><div class="tablewrap"><table>
<thead><tr><th scope="col">Name</th><th scope="col">Email</th><th scope="col">Role</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div>"""
        if a.is_org_admin:
            roles = [("member", "Member")] + ([("admin", "Admin")] if a.org_role == "owner" else [])
            body += f"""<form method="post" action="/org/invites" class="stack inviteform">{ui.csrf_field(csrf)}<h3>Invite someone</h3>
{ui.field("email", "Email (optional, restricts who can use the link)", type="email")}
{ui.select("role", "Role", roles, "member")}<button class="btn" type="submit">Create invitation link</button></form>"""
        body += "</section>"
        # AI consent
        if a.org_role == "owner":
            if org["ai_consent_at"]:
                ai = (f'<p>Consent recorded {ui.when(org["ai_consent_at"])}. Projects may enable AI-assisted import.</p>'
                      + ui.post_button("/org/ai-consent", "Withdraw consent", csrf, cls="btn", extra={"consent": "0"}))
            else:
                ai = ('<p>When enabled per project, AI-assisted import sends redacted conversation excerpts to the Claude API '
                      '(Anthropic) to find candidate decisions. Nothing is sent unless you consent here, a maintainer enables it for a '
                      'project, and the person importing chooses it.</p>'
                      + ("" if self.cfg.ai_available else '<p class="muted">AI processing is also turned off on this server.</p>')
                      + f'<form method="post" action="/org/ai-consent" class="stack">{ui.csrf_field(csrf)}<input type="hidden" name="consent" value="1">'
                      + ui.checkbox("confirm", "I consent, on behalf of this organization, to sending redacted conversation excerpts to Anthropic for this purpose.")
                      + '<button class="btn">Record consent</button></form>')
            body += f'<section class="card" aria-labelledby="ai-h"><h2 id="ai-h">External AI processing</h2>{ai}</section>'
        # tokens
        toks = self.db.execute("""SELECT t.*, p.slug FROM api_tokens t LEFT JOIN projects p ON p.id=t.project_id
                                  WHERE t.org_id=? AND t.revoked_at IS NULL AND (t.user_id=? OR ?) ORDER BY t.id DESC""",
                               (a.org_id, a.user_id, int(a.is_org_admin))).fetchall()
        def revoke(t):
            return ui.post_button(f"/tokens/{t['id']}/revoke", "Revoke", csrf, cls="btn small danger", aria=f"Revoke token {t['name']}")
        trs = "".join(f'<tr><td>{h(t["name"])}</td><td>{h(t["slug"] or "all projects")}</td><td>{h(t["scope"])}</td>'
                      f'<td>{ui.when(t["last_used_at"]) or "never"}</td><td>{revoke(t)}</td></tr>'
                      for t in toks)
        body += (f'<section class="card" aria-labelledby="tok-h"><h2 id="tok-h">API tokens</h2>'
                 + (f'<div class="tablewrap"><table><thead><tr><th scope="col">Name</th><th scope="col">Project</th><th scope="col">Scope</th>'
                    f'<th scope="col">Last used</th><th scope="col"><span class="sr-only">Actions</span></th></tr></thead><tbody>{trs}</tbody></table></div>'
                    if toks else '<p class="muted">No active tokens. Create one from a project\'s “Connect agents” page.</p>') + "</section>")
        if self.cfg.billing_enabled and a.is_org_admin:
            body += f'<section class="card"><h2>Billing</h2><p>Plan: <strong>{h(org["plan"])}</strong>. <a href="/org/billing">Manage billing</a></p></section>'
        if a.is_org_admin:
            body += f"""<section class="card stack" aria-labelledby="data-h"><h2 id="data-h">Your data</h2>
<p><a class="btn" href="/org/export.json" download>Export all organization data (JSON)</a></p>
{f'<p><a class="btn danger" href="/org/delete">Delete organization…</a></p>' if a.org_role == 'owner' else ''}</section>"""
        return self.render(req, "Organization", body)

    @route("POST", "/org/members")
    def org_members(self, req):
        auth.set_org_role(self.db, self.actor(req), int(req.form.get("user_id", 0)), req.form.get("role") or None)
        self.flash(req, "ok", "Membership updated.")
        return redirect("/org")

    @route("POST", "/org/invites")
    def org_invite(self, req):
        a = self.actor(req)
        raw = auth.create_invite(self.db, a, req.form.get("role", "member"), req.form.get("email") or None, check_limit=self.limit_checker)
        base = self.cfg.base_url or f"{req.scheme}://{req.host}"
        return self.org_page(req, invite_link=f"{base}/invite/{raw}")

    @route("POST", "/org/ai-consent")
    def org_ai_consent(self, req):
        a = self.actor(req)
        if a.org_role != "owner":
            raise HTTPError(403, "Only an owner can change AI consent.")
        give = req.form.get("consent") == "1"
        if give and req.form.get("confirm") != "1":
            self.flash(req, "error", "Tick the consent box to record consent.")
            return redirect("/org")
        with core.tx(self.db):
            self.db.execute("UPDATE orgs SET ai_consent_at=?, ai_consent_by=? WHERE id=?",
                            (now() if give else None, a.user_id if give else None, a.org_id))
            if not give:
                self.db.execute("UPDATE projects SET ai_enabled=0 WHERE org_id=?", (a.org_id,))
            core.audit(self.db, a, "org.ai_consent" if give else "org.ai_consent_withdrawn", "org", a.org_id)
        self.flash(req, "ok", "AI consent recorded." if give else "AI consent withdrawn; AI import is off in all projects.")
        return redirect("/org")

    @route("POST", "/tokens/(?P<tid>[0-9]+)/revoke")
    def token_revoke(self, req, tid):
        core.revoke_api_token(self.db, self.actor(req), int(tid))
        self.flash(req, "ok", "Token revoked.")
        return redirect("/org")

    @route("GET", "/org/export\\.json")
    def org_export(self, req):
        data = core.export_org(self.db, self.actor(req))
        resp = Response(json.dumps(data, indent=2, default=str), 200, "application/json")
        resp.headers.append(("Content-Disposition", 'attachment; filename="decision-ledger-export.json"'))
        return resp

    @route("GET", "/org/delete")
    def org_delete_form(self, req):
        a = self.actor(req)
        org = self.db.execute("SELECT * FROM orgs WHERE id=?", (a.org_id,)).fetchone()
        note = ("<p>Cancel any subscription first; deleting the organization does not cancel billing at the provider.</p>"
                if self.cfg.billing_enabled and org["subscription_status"] in billing.ACTIVE else "")
        body = f"""<div class="narrow">{ui.page_header(f"Delete {org['name']}?")}<div class="card stack">
<p>Every project, decision, member link and token in this organization is deleted permanently.</p>{note}
<form method="post" action="/org/delete" class="stack">{ui.csrf_field(req.state['csrf'])}
{ui.field("confirm", f"Type {org['slug']} to confirm", required=True, autocomplete="off")}
<button class="btn danger">Delete organization</button></form></div></div>"""
        return self.render(req, "Delete organization", body)

    @route("POST", "/org/delete")
    def org_delete(self, req):
        a = self.actor(req)
        org = self.db.execute("SELECT * FROM orgs WHERE id=?", (a.org_id,)).fetchone()
        if req.form.get("confirm", "").strip() != org["slug"]:
            raise HTTPError(400, "The confirmation did not match. Nothing was deleted.")
        if self.cfg.billing_enabled and org["subscription_status"] in billing.ACTIVE and not org["cancel_at_period_end"]:
            raise HTTPError(400, "Cancel the subscription before deleting the organization.")
        core.delete_org(self.db, a)
        resp = redirect("/")
        resp.delete_cookie("dl_org")
        return resp

    # ------------------------------------------------------------ billing
    @route("GET", "/org/billing")
    def billing_page(self, req):
        if not self.cfg.billing_enabled:
            raise HTTPError(404, "Billing is not enabled on this server.")
        a = self.actor(req)
        if not a.is_org_admin:
            raise HTTPError(403, "Only owners and admins can manage billing.")
        org = self.db.execute("SELECT * FROM orgs WHERE id=?", (a.org_id,)).fetchone()
        csrf = req.state["csrf"]
        prov = billing.provider(self.cfg)
        mode = '<span class="badge badge-pending">Test mode</span>' if prov.test_mode else '<span class="badge badge-rejected">Live mode</span>'
        note = {"success": ("ok", "Checkout finished. The plan updates when the payment provider confirms it (usually seconds)."),
                "cancelled": ("info", "Checkout cancelled. Nothing was charged.")}.get(req.query.get("checkout", ""))
        flash = f'<div class="flash flash-{note[0]}" role="status">{h(note[1])}</div>' if note else ""
        paid = billing.org_is_paid(org)
        if paid:
            end = ui.day(org["current_period_end"])
            if org["cancel_at_period_end"]:
                action = f'<p>Cancels at the end of the period{(" (" + end + ")") if end else ""}.</p>' + ui.post_button("/org/billing/resume", "Keep subscription", csrf, cls="btn")
            else:
                action = ui.post_button("/org/billing/cancel", "Cancel subscription", csrf, cls="btn danger")
        else:
            action = (f'<p>Free plan: {self.cfg.free_max_projects} project(s), {self.cfg.free_max_members} member(s).</p>'
                      + ui.post_button("/org/billing/checkout", "Subscribe monthly", csrf, cls="btn primary", extra={"interval": "month"})
                      + (" " + ui.post_button("/org/billing/checkout", "Subscribe yearly", csrf, cls="btn", extra={"interval": "year"})
                         if self.cfg.stripe_price_id_yearly else "")
                      + '<p class="muted">The price and currency are shown on the Stripe payment page before you pay.</p>')
        body = ui.page_header("Billing", f"{mode} Provider: Stripe", crumbs=[("/org", "Organization")]) + flash
        body += f"""<div class="card stack"><p>Plan: <strong>{h(org['plan'])}</strong> · Status: {h(org['subscription_status'] or 'none')}</p>{action}
<p class="muted">Payments are handled by Stripe Checkout. Decision Ledger never sees card details.</p></div>"""
        return self.render(req, "Billing", body)

    @route("POST", "/org/billing/(?P<action>checkout|cancel|resume)")
    def billing_action(self, req, action):
        if not self.cfg.billing_enabled:
            raise HTTPError(404)
        a = self.actor(req)
        if not a.is_org_admin:
            raise HTTPError(403, "Only owners and admins can manage billing.")
        org = self.db.execute("SELECT * FROM orgs WHERE id=?", (a.org_id,)).fetchone()
        prov = billing.provider(self.cfg)
        try:
            if action == "checkout":
                interval = req.form.get("interval", "month")
                url = prov.create_checkout(org, req.state["user"]["email"], self.cfg.base_url or f"{req.scheme}://{req.host}",
                                           interval=interval)
                core.audit(self.db, a, "billing.checkout_started", "org", a.org_id)
                if not url.startswith("https://"):
                    raise HTTPError(502, "The payment provider returned an unexpected checkout address.")
                return Response("", 303, headers=[("Location", url)])
            if action == "cancel":
                prov.cancel(org)
                self.db.execute("UPDATE orgs SET cancel_at_period_end=1 WHERE id=?", (a.org_id,))
                core.audit(self.db, a, "billing.cancel_requested", "org", a.org_id)
                self.flash(req, "ok", "Cancellation requested. The plan stays active until the end of the period.")
            else:
                prov.resume(org)
                self.db.execute("UPDATE orgs SET cancel_at_period_end=0 WHERE id=?", (a.org_id,))
                self.flash(req, "ok", "Subscription will continue.")
        except billing.BillingError as e:
            self.flash(req, "error", str(e))
        return redirect("/org/billing")

    @route("POST", "/webhooks/stripe", webhook=True)
    def stripe_webhook(self, req):
        if not (self.cfg.billing_enabled and self.cfg.billing_provider == "stripe"):
            return json_response({"error": "billing disabled"}, 404)
        status, msg = billing.handle_stripe_webhook(self.db, self.cfg, req.body, req.headers.get("stripe-signature", ""))
        return json_response({"result": msg}, status)

    # ------------------------------------------------------------ account
    @route("GET", "/account")
    def account_page(self, req, error=""):
        if not self.cfg.multi_user:
            raise HTTPError(404)
        u = req.state["user"]
        csrf = req.state["csrf"]
        err = f'<div class="flash flash-error" role="alert">{h(error)}</div>' if error else ""
        body = ui.page_header("Account", f"{h(u['name'])} · {h(u['email'])}") + err
        body += f"""<form method="post" action="/account/password" class="card stack narrowcard">{ui.csrf_field(csrf)}<h2>Change password</h2>
{ui.field("current", "Current password", type="password", required=True, autocomplete="current-password")}
{ui.field("new", "New password", type="password", required=True, autocomplete="new-password", help="At least 10 characters. Other sessions are signed out.")}
<button class="btn">Change password</button></form>
<section class="card stack narrowcard"><h2>Sessions</h2>{ui.post_button("/account/signout-all", "Sign out everywhere", csrf)}</section>
<section class="card stack narrowcard"><h2>Delete account</h2><p>Removes your account. Organizations where you are the only member are deleted
with it. Decisions you approved stay in shared projects without your name.</p><a class="btn danger" href="/account/delete">Delete account…</a></section>"""
        return self.render(req, "Account", body, 400 if error else 200)

    @route("POST", "/account/password")
    def account_password(self, req):
        try:
            auth.change_password(self.db, req.state["user"]["id"], req.form.get("current", ""), req.form.get("new", ""))
        except core.LedgerError as e:
            return self.account_page(req, str(e))
        return self.start_session(req, req.state["user"]["id"], "/account")

    @route("POST", "/account/signout-all")
    def account_signout_all(self, req):
        auth.end_all_sessions(self.db, req.state["user"]["id"])
        resp = redirect("/login")
        resp.delete_cookie("dl_session")
        return resp

    @route("GET", "/account/delete")
    def account_delete_form(self, req):
        body = f"""<div class="narrow">{ui.page_header("Delete your account?")}<form method="post" action="/account/delete" class="card stack">
{ui.csrf_field(req.state['csrf'])}{ui.field("password", "Password", type="password", required=True, autocomplete="current-password")}
<button class="btn danger">Delete my account</button></form></div>"""
        return self.render(req, "Delete account", body)

    @route("POST", "/account/delete")
    def account_delete(self, req):
        u = req.state["user"]
        if not auth.check_password(req.form.get("password", ""), u["password_hash"]):
            raise HTTPError(403, "Password is incorrect. The account was not deleted.")
        auth.delete_account(self.db, u["id"])
        resp = redirect("/login")
        resp.delete_cookie("dl_session")
        return resp

    # ------------------------------------------------------------ site admin
    @route("GET", "/admin")
    def admin_page(self, req):
        u = req.state["user"]
        if not u["is_site_admin"]:
            raise HTTPError(404)
        rows = self.db.execute("""SELECT o.*, (SELECT count(*) FROM memberships m WHERE m.org_id=o.id) members,
            (SELECT count(*) FROM projects p WHERE p.org_id=o.id) projects,
            (SELECT count(*) FROM decisions d WHERE d.org_id=o.id) decisions FROM orgs o ORDER BY o.id""").fetchall()
        trs = "".join(f'<tr><td>{h(r["name"])}</td><td>{r["members"]}</td><td>{r["projects"]}</td><td>{r["decisions"]}</td>'
                      f'<td>{h(r["plan"])} {h(r["subscription_status"] or "")}</td><td>{ui.day(r["created_at"])}</td></tr>' for r in rows)
        from .server import list_backups
        backups = list_backups(self.cfg)
        bl = "".join(f'<li><code>{h(b["name"])}</code> · {b["bytes"]:,} bytes · {ui.when(b["modified"])}</li>' for b in backups[:10])
        body = ui.page_header("Administration", "Site-wide view. Organization content is not shown here.")
        body += f"""<section class="card"><h2>Organizations</h2><div class="tablewrap"><table><thead><tr><th scope="col">Name</th><th scope="col">Members</th>
<th scope="col">Projects</th><th scope="col">Decisions</th><th scope="col">Plan</th><th scope="col">Created</th></tr></thead><tbody>{trs}</tbody></table></div></section>
<section class="card stack"><h2>Backups</h2><p class="muted">Directory: <code>{h(self.cfg.backup_dir or '(not configured: set DL_BACKUP_DIR)')}</code>
{f' · automatic every {self.cfg.backup_interval_hours} h, keeping {self.cfg.backup_keep}' if self.cfg.backup_interval_hours else ' · automatic backups off'}</p>
{ui.post_button("/admin/backup", "Back up now", req.state['csrf']) if self.cfg.backup_dir else ''}<ul>{bl}</ul></section>"""
        return self.render(req, "Admin", body)

    @route("POST", "/admin/backup")
    def admin_backup(self, req):
        if not req.state["user"]["is_site_admin"]:
            raise HTTPError(404)
        from .server import run_backup
        info = run_backup(self.cfg)
        core.audit(self.db, None, "admin.backup", None, None, org_id=None, path=info["path"])
        self.flash(req, "ok", f"Backup written: {info['path']} ({info['bytes']:,} bytes).")
        return redirect("/admin")

    # ------------------------------------------------------------ JSON API (token auth)
    def _api_actor(self, req):
        authz = req.headers.get("authorization", "")
        if not authz.lower().startswith("bearer "):
            raise HTTPError(401, "Bearer token required.")
        try:
            return core.actor_from_token(self.db, authz[7:].strip())
        except core.Forbidden as e:
            raise HTTPError(401, str(e)) from None

    def _api_project(self, actor, token, slug):
        p = core.get_project(self.db, actor, slug)
        if token["project_id"] is not None and token["project_id"] != p["id"]:
            raise core.NotFound("Project not found.")
        return p

    @route("GET", "/api/v1/projects", api=True)
    def api_projects(self, req):
        actor, token = self._api_actor(req)
        ps = core.list_projects(self.db, actor)
        if token["project_id"] is not None:
            ps = [p for p in ps if p["id"] == token["project_id"]]
        return json_response({"projects": [{"slug": p["slug"], "name": p["name"], "approved": p["approved"]} for p in ps]})

    @route("GET", "/api/v1/projects/(?P<slug>[a-z0-9\\-]+)/context", api=True)
    def api_context(self, req, slug):
        actor, token = self._api_actor(req)
        p = self._api_project(actor, token, slug)
        payload = core.context_payload(self.db, actor, p)
        if req.query.get("format") == "text":
            return Response(core.render_context(payload), 200, "text/plain; charset=utf-8")
        return json_response(payload)

    @route("POST", "/api/v1/projects/(?P<slug>[a-z0-9\\-]+)/decisions", api=True)
    def api_submit(self, req, slug):
        actor, token = self._api_actor(req)
        if token["scope"] != "write":
            raise HTTPError(403, "This token is read-only.")
        p = self._api_project(actor, token, slug)
        body = req.form
        from ..redact import redact
        did = core.create_decision(self.db, actor, p, redact(str(body.get("text", "")))[0],
                                   rationale=redact(str(body.get("rationale", "")))[0],
                                   source={"label": str(body.get("source", "")) or "Submitted through the API", "kind": "sync"},
                                   status="pending", origin="sync")
        return json_response({"id": did, "status": "pending"}, 201)


def _reason(status: int) -> str:
    from http import HTTPStatus
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return "Unknown"
