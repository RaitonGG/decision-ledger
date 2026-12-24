"""The web application: review interface, team administration, API, billing webhooks."""
from __future__ import annotations

import hmac
import json
import urllib.parse
import mimetypes
import re
import secrets
import threading
import time
import traceback
from pathlib import Path

from .. import auth, billing, core, importers, integrations, project_skills, skills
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
        self._skills_seen: dict[int, tuple[float, list]] = {}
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
            if req.path == "/" and self.cfg.multi_user and not self.needs_setup():
                return self.landing(req)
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

    def render(self, req: Request, title: str, body: str, status: int = 200, wide: bool = False) -> Response:
        flash = self.flashes.pop(req.cookies.get("dl_session") or "", [])
        ctx = {"user": req.state.get("user"), "orgs": req.state.get("orgs"), "org": req.state.get("org"),
               "csrf": req.state.get("csrf", ""), "flash": flash, "multi_user": self.cfg.multi_user,
               "edition": self.cfg.edition, "path": req.path, "wide": wide,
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
        body += f'<div class="card"><p>{h(message)}</p><p><a class="btn small" href="/">Back to projects</a></p></div>'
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
            raise HTTPError(403, "This sign-in link is not valid. Use the link printed by `hard-decision serve`.")
        actor = core.ensure_local(self.db)
        return self.start_session(req, actor.user_id)

    @route("GET", "/local-help", public=True)
    def local_help(self, req):
        body = '<div class="narrow">' + ui.page_header("Open Hard Decision from your terminal")
        body += ('<div class="card stack"><p>This copy runs on your computer for you alone, so there is no password. '
                 'Start it from a terminal and it opens here already signed in:</p>'
                 + ui.command("hard-decision serve --open") +
                 '<p class="muted">If it is already running, use the private link it printed when it started.</p></div></div>')
        return self.render(req, "Sign in", body)

    @route("GET", "/login", public=True)
    def login_form(self, req, error: str = ""):
        if not self.cfg.multi_user:
            return redirect("/local-help")
        if self.needs_setup():
            return redirect("/setup")
        nxt = req.query.get("next", "/")
        err = f'<div class="flash flash-error" role="alert">{h(error)}</div>' if error else ""
        signup = ('<p>New here? <a href="/signup">Create an account</a></p>' if self.cfg.allow_signup else
                  '<p class="muted">No account? Ask a teammate for an invitation link.</p>')
        body = f"""<div class="narrow auth">{ui.page_header("Sign in", "Review your team's decisions and connect your coding agents.")}{err}
<form method="post" action="/login" class="card stack">
<input type="hidden" name="csrf" value="__PRECSRF__"><input type="hidden" name="next" value="{h(nxt)}">
{ui.field("email", "Email", type="email", required=True, autocomplete="username")}
{ui.field("password", "Password", type="password", required=True, autocomplete="current-password")}
<button class="btn primary" type="submit">Sign in</button></form>{signup}
<p class="quiet"><a href="/about">What is Hard Decision?</a></p></div>"""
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
        body = f"""<div class="narrow auth">{ui.page_header("Set up Hard Decision", "Create the first administrator account. You can invite your team afterwards.")}{err}
<form method="post" action="/setup" class="card stack"><input type="hidden" name="csrf" value="__PRECSRF__">
{ui.field("setup_token", "Setup token", required=True, help="Printed in the server log at startup, or the value of DL_SETUP_TOKEN.")}
{ui.field("name", "Your name", required=True, autocomplete="name")}
{ui.field("email", "Email", type="email", required=True, autocomplete="username")}
{ui.field("password", "Password", type="password", required=True, autocomplete="new-password", help="At least 10 characters.")}
{ui.field("org_name", "Organization name", "My team", required=True, help="Your team or company. Projects and members belong to it.")}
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
        org_field = "" if invite else ui.field("org_name", "Team or organization name", required=True,
                                               help="You can invite teammates once you are in.")
        sub = "" if invite else "Set up a team in a minute. Next you create a project and connect your coding agent."
        body = f"""<div class="narrow auth">{ui.page_header("Create an account", sub)}{err}{inv_note}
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

    # ------------------------------------------------------------ signed-out front page
    def landing(self, req):
        """What a signed-out visitor to a team server sees first: what this is, and how a team uses it."""
        join = ('<a class="btn primary big" href="/signup">Create a team</a> <a class="btn big" href="/login">Sign in</a>'
                if self.cfg.allow_signup else
                '<a class="btn primary big" href="/login">Sign in</a> <span class="muted">New here? Ask a teammate for an invitation link.</span>')
        body = f"""<section class="hero"><p class="eyebrow">For teams that build with Claude Code and Codex</p>
<h1>Your coding agents forget what the team decided. This remembers it for them.</h1>
<p class="lead">Hard Decision notices the decisions you make while working with an agent, asks a person to approve them,
and gives the approved ones to every new session, on every teammate's computer.</p>
<p class="hero-actions">{join}</p></section>
<section class="how" aria-labelledby="how-h"><h2 id="how-h">How a team uses it</h2>
<ol class="howgrid">
<li><span class="hownum" aria-hidden="true">1</span><h3>Connect once</h3>
<p>Each developer runs one command in their code folder. It links the folder to a project here and adds the session hooks
for Claude Code and Codex.</p></li>
<li><span class="hownum" aria-hidden="true">2</span><h3>Work as usual</h3>
<p>When a session ends, it is read on the developer's own computer. Sentences like “from now on, use pnpm” or “we decided to drop
IE11” are sent here as suggestions. The rest of the conversation never leaves the computer.</p></li>
<li><span class="hownum" aria-hidden="true">3</span><h3>Approve what is right</h3>
<p>Someone on the team reviews the suggestions: approve, reword or reject. Nothing reaches an agent until a person approves it.</p></li>
<li><span class="hownum" aria-hidden="true">4</span><h3>Every session starts informed</h3>
<p>New sessions, and sessions that resume or compact, begin with the project's approved decisions. Each one keeps a link to where it was decided.</p></li>
</ol></section>
<section class="sample" aria-labelledby="sample-h"><h2 id="sample-h">What reviewing looks like</h2>
<div class="samplecard" role="img" aria-label="Example suggestion: Never add an ORM to this project; write SQL by hand. Found in a finished session, with the sentence it came from and Approve and Reject buttons.">
<p class="dtext">Never add an ORM to this project; write SQL by hand</p>
<blockquote class="said">no, stop. never add an ORM to this project, write the SQL by hand like the rest of the code</blockquote>
<p class="dmeta"><span class="badge badge-suggested">Suggested</span> <span class="muted">Found in a finished session · 4 min ago</span>
<span class="fakebtns"><span class="btn small ok">Approve</span><span class="btn small">Reject</span></span></p></div></section>
<section class="facts" aria-labelledby="facts-h"><h2 id="facts-h">Worth knowing</h2>
<ul><li>Secrets, tokens and email addresses are removed from suggestions before they are sent.</li>
<li>Editing an approved decision sends it back to review; agents stop receiving it until it is approved again.</li>
<li>Agents are given the decisions. They can still ignore or misread one, so this is a memory, not a guarantee.</li>
<li>It is open source. You can <a href="/self-hosting">run your own server</a>.</li></ul></section>"""
        return self.render(req, "Shared memory for coding agents", body, wide=True)

    @route("GET", "/about", public=True)
    def about(self, req):
        body = ui.page_header("How Hard Decision works")
        body += """<div class="card prose">
<p class="lead">Coding agents start every session with no memory of what you and your team already settled. Hard Decision keeps
those decisions, has a person approve each one, and hands the approved ones to every new session.</p>
<ol class="longsteps">
<li><strong>Connect.</strong> One command in a code folder links it to a project and adds the session hooks that Claude Code and
Codex document.</li>
<li><strong>Capture.</strong> When a session ends or is compacted, the conversation is read on the developer's computer.
Sentences that look like decisions become <em>suggestions</em>. On a team server only those sentences are sent, with secrets and
email addresses removed. You can also add a decision by hand or import a conversation file you choose.</li>
<li><strong>Review.</strong> A person approves or rejects each item. Suggestions and pending items are never given to agents.
Editing an approved decision sends it back to review.</li>
<li><strong>Supply.</strong> At session start, resume, <code>/clear</code> and after compaction, the hook adds the project's approved
decisions to the agent's context. You can also export them to <code>AGENTS.md</code> or <code>CLAUDE.md</code>.</li>
</ol>
<p>Each decision keeps a reference to where it was made and an excerpt. Sources from files that are still on the same computer can be
re-checked; typed references and excerpts sent from another computer are marked as unverified.</p>
<p>An agent can still ignore or misread a decision. Hard Decision makes the decisions available; it cannot make an agent follow them.</p>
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
                   f'<p class="disclosure"><strong>Disclosure:</strong> {h(disclosure)} Hard Decision is not affiliated with or '
                   f'endorsed by Hostinger. Any VPS that runs Docker works.</p></div>')
        body = ui.page_header("Self-hosting", "Run your own Hard Decision. No subscription is needed.")
        body += """<div class="card prose"><p>The self-hosted edition is the same program with accounts and team permissions, and no
billing code path. It runs as one container with a SQLite database on a volume.</p>
<pre><code>git clone &lt;your copy of this repository&gt; hard-decision
cd hard-decision/deploy
cp .env.example .env    # set DL_BASE_URL, DL_SETUP_TOKEN
docker compose up -d
docker compose logs app  # shows the setup token if you did not set one</code></pre>
<p>Backups: <code>docker compose exec app hard-decision backup</code>. See the README for updates, restore and TLS.</p></div>""" + aff
        return self.render(req, "Self-hosting", body)

    # ------------------------------------------------------------ projects
    def _local_connections(self) -> dict[str, list[dict]]:
        """Local edition: code folders whose agent hooks loaded a project from this ledger, read from the hook log."""
        import os
        out: dict[str, dict] = {}
        try:
            mine = os.path.abspath(self.cfg.db_path)
            for r in integrations.last_hook_runs(400):
                if r.get("status") != "ok" or r.get("agent") not in ("claude", "codex") or not r.get("cwd"):
                    continue
                link = integrations.find_link(r["cwd"])
                if not link or link[1].get("server") or not link[1].get("project"):
                    continue
                root = str(link[0])
                if os.path.abspath(integrations._link_db_path(link[0], link[1], self.cfg)) != mine:
                    continue
                c = out.setdefault(root, {"id": None, "name": root, "slug": link[1]["project"], "agents": set(), "last_used_at": 0,
                                          "user_name": "", "scope": "local"})
                c["agents"].add("Claude Code" if r["agent"] == "claude" else "Codex")
                c["last_used_at"] = max(c["last_used_at"], int(r.get("at") or 0))
        except Exception:  # the log is a convenience; never break a page over it
            return {}
        by_slug: dict[str, list[dict]] = {}
        for c in sorted(out.values(), key=lambda c: -c["last_used_at"]):
            by_slug.setdefault(c["slug"], []).append(c)
        return by_slug

    def _connections(self, a, p) -> list[dict]:
        if self.cfg.multi_user:
            return core.project_connections(self.db, a, p)
        return self._local_connections().get(p["slug"], [])

    @route("GET", "/")
    def home(self, req):
        a = req.state.get("actor")
        if not a:
            body = ui.page_header("You are not on a team yet") + ('<div class="card"><p>Ask a teammate for an invitation link, '
                                                                  'then open it while signed in.</p></div>')
            return self.render(req, "Projects", body)
        show_archived = req.query.get("archived") == "1"
        projects = core.list_projects(self.db, a, include_archived=show_archived)
        if self.cfg.multi_user:
            seen = {r["project_id"]: r["seen"] for r in self.db.execute(
                """SELECT project_id, max(coalesce(last_used_at,0)) seen FROM api_tokens
                   WHERE org_id=? AND revoked_at IS NULL AND project_id IS NOT NULL GROUP BY project_id""", (a.org_id,))}
            connected = {p["id"]: bool(seen.get(p["id"])) for p in projects}
        else:
            local = self._local_connections()
            connected = {p["id"]: bool(local.get(p["slug"])) for p in projects}
        if not projects and not show_archived:
            if not a.is_org_admin:
                body = ui.page_header("Projects", h(req.state["org"]["name"]))
                body += ui.empty_state("No projects for you yet", "A team owner or admin needs to add you to a project.")
                return self.render(req, "Projects", body)
            body = f"""<div class="welcome">{ui.page_header("Start with one codebase", "A project holds the decisions for one codebase. You can add more later.")}
<form method="post" action="/projects/new" class="card stack">{ui.csrf_field(req.state['csrf'])}
{ui.field("name", "Project name", required=True, maxlength=120, help="Usually the name of the repository, for example “checkout-service”.")}
{self._capture_choice()}
<button class="btn primary" type="submit">Create project</button></form>
<div class="next3"><h2>What happens next</h2>
<ol><li><strong>Connect your coding agent</strong> with one command in your code folder.</li>
<li><strong>Work as usual.</strong> Decisions you make in sessions show up here as suggestions.</li>
<li><strong>Approve the right ones.</strong> Every new session then starts with them.</li></ol></div></div>"""
            return self.render(req, "Projects", body)
        new_btn = ('<a class="btn primary" href="/projects/new">New project</a>' if a.is_org_admin else "")
        waiting = sum(p["to_review"] for p in projects if not p["archived_at"])
        sub = h(req.state["org"]["name"]) if self.cfg.multi_user else ""
        if waiting:
            sub += (" · " if sub else "") + f"{ui.plural(waiting, 'decision')} waiting for review"
        body = ui.page_header("Projects", sub, new_btn)
        cards = []
        for p in projects:
            arch = ' <span class="badge badge-rejected">Archived</span>' if p["archived_at"] else ""
            if p["to_review"]:
                review = f'<span class="pill pill-review">{p["to_review"]} to review</span>'
            elif p["approved"]:
                review = '<span class="pill">All reviewed</span>'
            else:
                review = '<span class="pill">No decisions yet</span>'
            conn = ("" if connected.get(p["id"]) or p["archived_at"] else
                    '<span class="pill pill-warn">No agent connected</span>')
            cards.append(f"""<li class="pcard"><a href="/p/{h(p['slug'])}"><h2>{h(p['name'])}{arch}</h2>
<p class="pdesc">{h(ui.clip(p['description'], 110)) or '<span class="muted">No description</span>'}</p>
<p class="pstats">{review}{conn}</p>
<p class="pfoot">{ui.plural(p['approved'], 'approved decision')}</p></a></li>""")
        body += f'<ul class="pgrid">{"".join(cards)}</ul>' if cards else ui.empty_state("No projects", "Nothing to show here.")
        body += ('<p class="quiet"><a href="/?archived=1">Show archived projects</a></p>' if not show_archived
                 else '<p class="quiet"><a href="/">Hide archived projects</a></p>')
        return self.render(req, "Projects", body)

    @route("GET", "/projects/new")
    def project_new_form(self, req, error=""):
        err = f'<div class="flash flash-error" role="alert">{h(error)}</div>' if error else ""
        body = f"""<div class="narrow">{ui.page_header("New project", crumbs=[("/", "Projects")])}{err}
<form method="post" action="/projects/new" class="card stack">{ui.csrf_field(req.state['csrf'])}
{ui.field("name", "Project name", required=True, maxlength=120)}
{ui.field("description", "Description (optional)", textarea=True, rows=3, maxlength=1000)}
{self._capture_choice()}
<button class="btn primary" type="submit">Create project</button></form></div>"""
        return self.render(req, "New project", body, 400 if error else 200)

    def _capture_choice(self) -> str:
        where = ("read on each developer's computer, and only sentences that look like decisions are sent here, with secrets removed"
                 if self.cfg.multi_user else "scanned on this computer; nothing is sent anywhere")
        return ui.checkbox("auto_capture", "Suggest decisions from finished Claude Code and Codex sessions", True,
                           help=f"Recommended. When a session in a connected folder ends, its conversation is {where}. "
                                "Nothing reaches an agent until someone approves it. You can change this later.")

    @route("POST", "/projects/new")
    def project_new(self, req):
        try:
            a = self.actor(req)
            p = core.create_project(self.db, a, req.form.get("name", ""), req.form.get("description", ""),
                                    check_limit=self.limit_checker)
            if req.form.get("auto_capture") == "1":
                core.update_project_settings(self.db, a, p, auto_capture=1)
        except (core.Invalid, core.LimitReached) as e:
            return self.project_new_form(req, str(e))
        return redirect(f"/p/{p['slug']}")

    def _project(self, req, slug):
        return core.get_project(self.db, self.actor(req), slug)

    def _head(self, req, p, active: str, q: str = "") -> tuple[str, dict, list[dict]]:
        """The project header shared by its sections. Returns (html, counts, connections)."""
        a = self.actor(req)
        c = core.counts(self.db, a, p)
        conns = self._connections(a, p)
        connected = any(x["last_used_at"] for x in conns)
        overlaps = self._skill_overlaps(a, p, conns)
        html = ui.project_header(p, active, c, can_manage=core.can(self.db, a, p, "manage"), connected=connected, q=q,
                                 skills=None if overlaps is None else len(overlaps))
        if p["archived_at"]:
            html += '<div class="flash flash-warn" role="status">This project is archived. Its decisions are not given to agents.</div>'
        return html, c, conns

    def _add_actions(self, req, p) -> str:
        a = self.actor(req)
        acts = ""
        if core.can(self.db, a, p, "create"):
            acts += f'<a class="btn small" href="/p/{h(p["slug"])}/new">Add a decision</a>'
        if core.can(self.db, a, p, "import"):
            acts += f'<a class="btn small ghost" href="/p/{h(p["slug"])}/import">Import a conversation</a>'
        return acts

    def _dcard(self, req, p, r, *, back: str, can_review: bool, selectable: bool) -> str:
        verifs = (r["verifications"] or "").split(",")
        problem = next((v for v in ("changed", "unavailable") if v in verifs), "")
        waiting = r["status"] in ("suggested", "pending") and not r["archived_at"]
        acts = ""
        if can_review and waiting:
            acts = (ui.post_button(f"/d/{r['id']}/approve", "Approve", req.state["csrf"], cls="btn small ok",
                                   extra={"back": back}, aria=f"Approve decision {r['id']}") +
                    ui.post_button(f"/d/{r['id']}/reject", "Reject", req.state["csrf"], cls="btn small",
                                   extra={"back": back}, aria=f"Reject decision {r['id']}"))
        origin = ui.ORIGIN_LABEL.get(r["origin"], r["origin"])
        if r["origin"] == "manual" and r.get("created_by_name") and self.cfg.multi_user:
            origin = f"Added by {r['created_by_name']}"
        bits = [h(origin)]
        if r["revision"] > 1:
            bits.append("edited")
        bits.append(ui.ago(r["updated_at"]))
        said = ""
        ex = ui.clip(r.get("first_excerpt") or "", 260)
        if waiting and ex and ex.strip("… ").lower() != r["text"].strip().lower():
            said = f'<blockquote class="said"><span class="sr-only">From the conversation: </span>{h(ex)}</blockquote>'
        sel = (f'<input class="dsel" type="checkbox" name="ids" value="{r["id"]}" form="bulk" aria-label="Select decision {r["id"]}">'
               if selectable else "")
        warn = f" {ui.verif_badge(problem)}" if problem else ""
        arch = ' <span class="badge badge-rejected">Archived</span>' if r["archived_at"] else ""
        return f"""<li class="dcard status-{h(r['status'])}">{sel}
<div class="dmain"><p class="dtext"><a href="/d/{r['id']}">{h(r['text'])}</a></p>{said}
<p class="dmeta">{ui.badge(r['status'])}{arch}{warn} <span class="muted">{' · '.join(bits)}</span></p></div>
<div class="dact">{acts}<a class="btn small ghost" href="/d/{r['id']}">Open<span class="sr-only"> decision {r['id']}</span></a></div></li>"""

    @route("GET", "/p/(?P<slug>[a-z0-9\\-]+)")
    def project_page(self, req, slug):
        a = self.actor(req)
        p = self._project(req, slug)
        q = req.query.get("q", "").strip()
        view = req.query.get("view", "review")
        if view not in ("review", "approved", "rejected", "archived", "all"):
            view = "review"
        if q:
            view = "all"
        head, c, conns = self._head(req, p, "review" if view == "review" else "decisions", q)
        connected = any(x["last_used_at"] for x in conns)
        can_review = core.can(self.db, a, p, "review")
        ps = h(p["slug"])
        total = sum(c.values())
        body = head
        back = f"/p/{p['slug']}" + (f"?view={view}" if view != "review" else "") + (f"&q={urllib.parse.quote(q)}" if q else "")

        if view == "review":
            same = [g for g in self._skill_overlaps(a, p, conns) or [] if g["score"] >= skills.STRONG]
            if same:
                eg = " and ".join(f"<code>{h(m.id)}</code>" for m in same[0]["members"])
                body += (f'<div class="callout"><p><strong>Some of your skills do the same job</strong>, for example {eg}. '
                         f'Pick the ones agents should use.</p><a class="btn small" href="/p/{ps}/skills">Compare skills</a></div>')
            rows = [r for r in core.list_decisions(self.db, a, p) if r["status"] in ("suggested", "pending")]
            if total == 0:
                return self.render(req, p["name"], body + self._getting_started(req, p, connected))
            if not rows:
                lead = "Agents are given" if connected else "This project has"
                note = (f'{lead} {ui.plural(c["approved"], "approved decision")}{" from this project" if connected else ""}. '
                        f'<a href="/p/{ps}?view=approved">See {"it" if c["approved"] == 1 else "them"}</a>'
                        ) if c["approved"] else "There are no approved decisions yet."
                body += ui.empty_state("Nothing to review", note, self._add_actions(req, p))
                if not connected and not p["archived_at"]:
                    body += (f'<div class="callout"><p><strong>No agent is connected to this project yet.</strong> Until one is, '
                             f'nothing new arrives here and no session receives these decisions.</p>'
                             f'<a class="btn primary small" href="/p/{ps}/agents">Connect an agent</a></div>')
                return self.render(req, p["name"], body)
            body += (f'<div class="sechead"><div><h2>{ui.plural(len(rows), "decision")} waiting for you</h2>'
                     f'<p class="muted">Approve what the team really decided. Reject the rest; rejected items are not suggested again.</p></div>'
                     f'<div class="actions">{self._add_actions(req, p)}</div></div>')
            if can_review:
                all_ids = ",".join(str(r["id"]) for r in rows)
                body += f"""<form id="bulk" method="post" action="/p/{ps}/bulk" class="bulkbar" aria-label="Review several at once">
{ui.csrf_field(req.state['csrf'])}<input type="hidden" name="back" value="{h(back)}"><input type="hidden" name="shown" value="{h(all_ids)}">
<label class="check"><input type="checkbox" data-select-all="bulk"> Select all</label> <span class="muted" data-selected-count aria-live="polite"></span>
<button class="btn small ok" type="submit" name="action" value="approve">Approve selected</button>
<button class="btn small" type="submit" name="action" value="reject">Reject selected</button>
<button class="btn small ghost" type="submit" name="action" value="reject-shown" data-confirm="Reject all {len(rows)} shown? Rejected items are not suggested again, and you can still approve them later from Decisions, under Rejected.">Reject all {len(rows)} shown</button>
</form>"""
            else:
                body += '<p class="muted">You can read these, but only reviewers and maintainers can approve or reject.</p>'
            items = [self._dcard(req, p, r, back=back, can_review=can_review, selectable=can_review) for r in rows]
            body += f'<ul class="dlist">{"".join(items)}</ul>'
            return self.render(req, p["name"], body)

        status = {"approved": "approved", "rejected": "rejected"}.get(view)
        rows = core.list_decisions(self.db, a, p, status=status, q=q, archived=(view == "archived"))
        if view == "all" and q:
            rows += core.list_decisions(self.db, a, p, q=q, archived=True)
        chips = [("approved", "Approved", c["approved"]), ("rejected", "Rejected", c["rejected"]),
                 ("archived", "Archived", c["archived"]), ("all", "Everything", None)]
        chip_html = "".join(
            f'<li><a href="/p/{ps}?view={k}"{" aria-current=page" if k == view and not q else ""}>{t}'
            f'{f" <span class=tabcount>{n}</span>" if n is not None else ""}</a></li>' for k, t, n in chips)
        if q:
            title = f'{ui.plural(len(rows), "result")} for “{h(q)}”'
            lead = f'Searched decision text, sources and excerpts. <a href="/p/{ps}?view=approved">Clear search</a>'
        else:
            title, lead = {
                "approved": ("What agents are told", f'Every new session in a connected folder starts with these. '
                                                     f'<a href="/p/{ps}/agents#preview">See the exact text</a>'),
                "rejected": ("Rejected", "Turned down by a reviewer. Similar sentences are not suggested again."),
                "archived": ("Archived", "Kept for the record. Agents do not receive archived decisions."),
                "all": ("Everything", "All decisions in this project, whatever their state."),
            }[view]
        body += (f'<div class="sechead"><div><h2>{title}</h2><p class="muted">{lead}</p></div>'
                 f'<div class="actions">{self._add_actions(req, p)}</div></div>'
                 f'<nav aria-label="Decision filter" class="chips"><ul>{chip_html}</ul></nav>')
        if view == "approved" and rows and not connected and not p["archived_at"] and not q:
            body += (f'<div class="callout"><p><strong>No agent is connected yet</strong>, so no session receives these decisions.</p>'
                     f'<a class="btn primary small" href="/p/{ps}/agents">Connect an agent</a></div>')
        if not rows:
            msg = {"approved": "No approved decisions yet. Approve something in Review and it appears here.",
                   "rejected": "Nothing has been rejected.", "archived": "Nothing is archived."}.get(view, "No decisions here.")
            if q:
                msg = "No decisions match your search."
            body += ui.empty_state("Nothing here", h(msg))
        else:
            items = [self._dcard(req, p, r, back=back, can_review=can_review, selectable=False) for r in rows]
            body += f'<ul class="dlist">{"".join(items)}</ul>'
        return self.render(req, p["name"], body)

    def _getting_started(self, req, p, connected: bool) -> str:
        ps = h(p["slug"])
        capture_on = bool(p["auto_capture"])
        who = "your coding agent" if not self.cfg.multi_user else "your coding agents"
        s1 = (f'<p>A folder on a computer is linked to this project.</p>' if connected else
              f'<p>Run one command in your code folder. It links the folder to this project and adds the session hooks for '
              f'Claude Code and Codex.</p><p><a class="btn primary" href="/p/{ps}/agents">Connect an agent</a></p>')
        if capture_on:
            s2 = ('<p>When a session ends, sentences that look like decisions (“from now on…”, “we decided…”, “don’t use…”) '
                  'arrive here as suggestions.</p>')
        else:
            s2 = (f'<p>Suggestions from finished sessions are switched off for this project, so decisions are only added by hand '
                  f'or by importing a conversation. You can switch them on under <a href="/p/{ps}/agents">Connect</a>.</p>')
        s3 = '<p>You approve what the team really decided. Every new session then starts with the approved decisions.</p>'
        steps = ui.steps([("done" if connected else "now", f"Connect {who}", s1),
                          ("now" if connected else "later", "Work as usual", s2),
                          ("later", "Approve what is right", s3)])
        return (f'<section class="started" aria-labelledby="gs-h"><h2 id="gs-h">Get this project going</h2>{steps}'
                f'<p class="quiet">Want something in here right now? {self._add_actions(req, p)}</p></section>')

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
            state = '<div class="flash flash-warn" role="status">Suggestion found in a conversation. Nobody has reviewed it yet, so agents do not receive it.</div>'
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
            elif loc.get("filename") and d["origin"] == "capture":
                loc_bits.append(f'Session file: <code>{h(loc["filename"])}</code> (stays on that computer)')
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
{f'<span class="muted">— {h(r["note"])}</span>' if r['note'] else ''}<details><summary>Text at this revision</summary><p>{h(r['text'])}</p></details></li>"""
                       for r in d["revisions"])
        body = ui.page_header(f"Decision #{d['id']}", f"{ui.badge(d['status'])} {ui.injected_note(d)} · revision {d['revision']}",
                              crumbs=[("/", "Projects"), (f"/p/{p['slug']}", p["name"])])
        body += state
        body += f'<section class="card decision" aria-labelledby="dtext-h"><h2 id="dtext-h" class="sr-only">Decision text</h2><p class="bigtext">{h(d["text"])}</p>'
        if d["rationale"]:
            body += f'<p class="rationale"><strong>Rationale:</strong> {h(d["rationale"])}</p>'
        body += f'<p class="muted">Created {ui.ago(d["created_at"])} by {h(d["created_by_name"] or "unknown")}</p>'
        body += f'<div class="actionbar">{"".join(acts)}</div></section>'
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
<p>Prefer the command line for local files: <code>hard-decision import FILE --project {h(p['slug'])}</code>. It also records the file path so the source can be re-checked later.</p></aside></div>"""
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
    def _install_command(self) -> str:
        src = self.cfg.source_url
        # A changed copy names its own repository and installs from there. Ours installs the release from PyPI.
        if src.startswith("https://") and src != type(self.cfg).source_url:
            return f'pipx install "git+{src}"'
        return "pipx install hard-decision"

    @route("GET", "/p/(?P<slug>[a-z0-9\\-]+)/agents")
    def agents_page(self, req, slug, new_token=""):
        a = self.actor(req)
        p = self._project(req, slug)
        head, c, conns = self._head(req, p, "connect")
        ps = h(p["slug"])
        csrf = req.state["csrf"]
        payload = core.context_payload(self.db, a, p)
        text = core.render_context(payload, footer_cmd=f"hard-decision export --project {p['slug']}")
        base = self.cfg.base_url or f"{req.scheme}://{req.host}"
        can_manage = core.can(self.db, a, p, "manage")
        can_write = core.can(self.db, a, p, "create")
        capture_on = bool(p["auto_capture"])
        body = head

        # 1. Who is connected
        if conns:
            lis = []
            for x in conns:
                if self.cfg.multi_user:
                    seen = f"last used {ui.ago(x['last_used_at'])}" if x["last_used_at"] else "not used yet"
                    what = "reads decisions, sends suggestions" if x["scope"] == "write" else "reads decisions only"
                    mine = x["user_id"] == a.user_id or a.is_org_admin
                    rm = ui.post_button(f"/tokens/{x['id']}/revoke", "Disconnect", csrf, cls="btn small ghost danger",
                                        extra={"back": f"/p/{p['slug']}/agents"}, aria=f"Disconnect {x['name']}") if mine else ""
                    lis.append(f'<li><span class="dot{" dot-on" if x["last_used_at"] else ""}" aria-hidden="true"></span>'
                               f'<div><strong>{h(x["name"])}</strong><br><span class="muted">{h(x["user_name"])} · {what} · {seen}</span></div>{rm}</li>')
                else:
                    lis.append(f'<li><span class="dot dot-on" aria-hidden="true"></span><div><strong><code>{h(x["name"])}</code></strong><br>'
                               f'<span class="muted">{h(" and ".join(sorted(x["agents"])))} · last session started {ui.ago(x["last_used_at"])}</span></div></li>')
            status = f'<ul class="conns">{"".join(lis)}</ul>'
        else:
            status = ('<p class="muted">Nothing is connected yet. Until a folder is connected, no session receives this project\'s '
                      'decisions and no suggestions arrive.</p>')
        thing = "computers" if self.cfg.multi_user else "folders"
        body += f'<section class="card" aria-labelledby="conn-h"><h2 id="conn-h">Connected {thing}</h2>{status}</section>'

        # 2. How to connect
        if self.cfg.edition == "local":
            capture = ("on: finished sessions in linked folders add suggestions here" if capture_on else "off for this project")
            setup = ui.steps([
                ("now", "Run this in the code folder you work on",
                 ui.command(f'hard-decision setup --name "{p["name"]}"') +
                 '<p class="muted">It links the folder to this project, adds the hooks for every agent found on this computer, and '
                 'turns on suggestions from finished sessions. Add <code>--no-capture</code> to leave suggestions off.</p>'),
                ("later", "Start a new Claude Code or Codex session there",
                 '<p class="muted">It begins with the approved decisions shown below. Claude Code may ask you once to review the new '
                 'hooks in <code>/hooks</code>; Codex asks you to trust them.</p>'),
                ("later", "Not working?", ui.command("hard-decision doctor") +
                 '<p class="muted">Shows the link, the installed hooks and the most recent hook runs.</p>')])
            setup += f'<p class="muted">Suggestions from finished sessions are {h(capture)}.</p>'
            src = self.cfg.source_url
            if src.startswith("https://github.com/"):
                raw = src.replace("https://github.com/", "https://raw.githubusercontent.com/").rstrip("/") + "/main/INSTALL.md"
                setup += ('<div class="askagent"><h3>Or ask your agent to do it</h3><p class="muted">Paste this into Claude Code or Codex, '
                          'opened in the code folder. It sets the folder up and tells you what it did.</p>'
                          + ui.command(f"Install Hard Decision in this project. Follow {raw} step by step, then tell me what you did.")
                          + "</div>")
            title = "Connect a folder"
        else:
            if new_token:
                tok = (f'<div class="tokenbox" role="status"><p><strong>Your token.</strong> It is shown only this once.</p>'
                       f'<div class="cmd"><pre><code class="token">{h(new_token)}</code></pre>'
                       f'<button class="btn small copy" type="button" data-copy-prev>Copy</button></div>'
                       f'<p class="muted">It can read this project\'s approved decisions'
                       f'{" and send suggestions for review" if can_write else ""}. It cannot approve, edit or delete anything.</p></div>')
            else:
                default = f"{req.state['user']['name']}'s computer"
                tok = (f'<form method="post" action="/p/{ps}/tokens" class="tokenform">{ui.csrf_field(csrf)}'
                       f'{ui.field("label", "Name for this computer", default, maxlength=60)}'
                       f'<button class="btn primary" type="submit">Create token</button></form>')
            setup = ui.steps([
                ("done" if new_token else "now", "Install the command-line tool", ui.command(self._install_command()) +
                 '<p class="muted">Once per computer. Needs Python 3.10 or newer.</p>'),
                ("done" if new_token else "now", "Create a token for this computer", tok),
                ("now" if new_token else "later", "Run this in your code folder", ui.command(f"hard-decision connect {base}/p/{p['slug']}") +
                 '<p class="muted">Paste the token when asked. The command links the folder to this project and adds the session hooks '
                 'for Claude Code and Codex.</p>'),
                ("later", "Start a new agent session in that folder",
                 '<p class="muted">It begins with the approved decisions shown below. Claude Code may ask you once to review the new hooks '
                 'in <code>/hooks</code>; Codex asks you to trust them. This page shows the computer as connected after its first session.</p>')])
            title = "Connect a computer"
        body += f'<section class="card" aria-labelledby="how-h"><h2 id="how-h">{title}</h2>{setup}</section>'

        # 3. Suggestions from sessions
        if self.cfg.multi_user:
            what = ('When a connected session ends or is compacted, the conversation is read <strong>on the developer\'s computer</strong>. '
                    'Sentences that look like decisions are sent here as suggestions, with secrets and email addresses removed. '
                    'The rest of the conversation is never sent, and nothing reaches an agent until someone approves it.')
        else:
            what = ('When a session in a connected folder ends or is compacted, its conversation is scanned on this computer and '
                    'sentences that look like decisions are added as suggestions. Nothing is sent anywhere.')
        toggle = ""
        if can_manage:
            toggle = ui.post_button(f"/p/{p['slug']}/capture", "Turn off" if capture_on else "Turn on suggestions", csrf,
                                    cls="btn small" if capture_on else "btn small primary", extra={"on": "0" if capture_on else "1"})
        state = ('<span class="pill pill-ok">On</span>' if capture_on else '<span class="pill">Off</span>')
        off_note = ("" if capture_on else '<p class="muted">While this is off, decisions only get here when someone adds one by hand or '
                                          'imports a conversation file.</p>')
        body += (f'<section class="card" aria-labelledby="cap-h"><div class="cardhead"><h2 id="cap-h">Suggestions from finished sessions '
                 f'{state}</h2>{toggle}</div><p>{what}</p>{off_note}</section>')

        # 4. What agents get
        body += f"""<section class="card" id="preview" aria-labelledby="prev-h"><div class="cardhead"><h2 id="prev-h">Exactly what agents receive now</h2>
<button class="btn small" type="button" data-copy-target=".preview">Copy</button></div>
<p class="muted">{len(payload['decisions'])} approved decision(s) · {len(text):,} of {core.CONTEXT_CHAR_LIMIT:,} characters.
Added to the agent's context at session start, resume, <code>/clear</code> and after compaction.</p>
<pre class="preview" tabindex="0" aria-label="Context preview">{h(text)}</pre></section>
<details class="card more"><summary>Other ways to give agents the decisions</summary>
<p>If hooks are unavailable (an older agent version, a Codex folder that is not trusted, or a policy that allows only administrator
hooks), use one of these:</p>
<p><a class="btn small" href="/p/{ps}/export.md" download>Download as Markdown</a>
<a class="btn small" href="/p/{ps}/export.json" download>Download JSON</a></p>
<ul><li>Write them into <code>AGENTS.md</code> (Codex) or <code>CLAUDE.md</code> (Claude Code) from a connected folder:
<code>hard-decision write-context AGENTS.md</code>. Run it again after approving changes.</li>
<li>Mid-session, paste the Markdown or ask the agent to read the exported file.</li></ul></details>"""
        return self.render(req, f"Connect · {p['name']}", body)

    # ------------------------------------------------------------ skills (local edition: skill folders are on this computer)
    def _skill_folders(self, a, p) -> list[str]:
        return [x["name"] for x in self._connections(a, p)]

    def _skill_overlaps(self, a, p, conns, fresh: bool = False) -> list[dict] | None:
        """Open overlaps for the tab count and the note on Review. Kept for a minute; never breaks a page."""
        if self.cfg.edition != "local" or p["archived_at"]:
            return None
        hit = self._skills_seen.get(p["id"])
        if hit and not fresh and time.time() - hit[0] < 60:
            return hit[1]
        try:
            groups = skills.overview(self.db, a, p, [x["name"] for x in conns])["groups"]
        except Exception:
            traceback.print_exc()
            groups = []
        self._skills_seen[p["id"]] = (time.time(), groups)
        return groups

    def _skill_card(self, req, p, g, n: int, can_review: bool) -> str:
        members, best = g["members"], g["best"]
        csrf, ps = req.state["csrf"], h(p["slug"])
        ids = "".join(f'<input type="hidden" name="ids" value="{h(m.id)}">' for m in members)
        agents = " and ".join(skills.AGENT_NAME[x] for x in g["agents"])
        if g["same_text"]:
            head = "These are copies of the same skill"
        elif g["score"] is None:
            head = "Compare these skills"
        elif g["score"] >= skills.STRONG:
            head = "These skills look like they do the same job"
        else:
            head = "These skills may overlap"
        rec = "It's a close call, but we'd keep" if g["tie"] else ("We'd keep" if g["clear"] else "We'd lean towards")
        why = "".join(f"<li>{h(r[:1].upper() + r[1:])}.</li>" for r in g["reasons"])
        why = f"<ul>{why}</ul>" if why else ""
        for sid, points in g["for_others"]:
            why += f'<p class="skother">In favour of <code>{h(sid)}</code>: {h("; ".join(points))}.</p>'
        lead = f"<p><strong>{rec} <code>{h(best.id)}</code>.</strong></p>"
        if g["unsure"]:
            lead, best = "<p><strong>No clear winner.</strong> Nothing we can measure sets them apart, so go by the descriptions.</p>", None
        opts = ""
        for m in members:
            use = f"Used in {ui.plural(m.sessions, 'session')} here, last {ui.ago(m.last_used_at)}" if m.sessions else "Not used here yet"
            facts = [use, h(m.where[:1].upper() + m.where[1:]), ui.plural(m.lines, "line")]
            btn = (f'<button class="btn small{" ok" if m is best else ""}" type="submit" name="chosen" value="{h(m.id)}">'
                   f'Use {h(m.id)}</button>') if can_review else ""
            tag = ' <span class="pill pill-ok">Recommended</span>' if m is best else ""
            opts += (f'<li class="skopt"><h3><code>{h(m.id)}</code>{tag}</h3>'
                     f'<p>{h(ui.clip(m.description, 320)) or "No description."}</p>'
                     f'<p class="muted skfacts">{" · ".join(facts)}<br><code>{h(skills.short_path(m.path))}</code></p>{btn}</li>')
        keep = '<button class="btn small ghost" type="submit" name="keep" value="1">Keep them all, they do different things</button>' \
            if can_review else ""
        return f"""<section class="card skgroup" aria-labelledby="sk-{n}"><div class="cardhead"><h2 id="sk-{n}">{head}</h2>
<span class="muted">{"Both" if len(members) == 2 else "All"} available to {h(agents)}</span></div>
<div class="skrec">{lead}{why}</div>
<form method="post" action="/p/{ps}/skills/choose">{ui.csrf_field(csrf)}{ids}<ul class="skopts">{opts}</ul>{keep}</form></section>"""

    @route("GET", "/p/(?P<slug>[a-z0-9\\-]+)/skills")
    def skills_page(self, req, slug):
        if self.cfg.edition != "local":
            raise HTTPError(404, "Skills are only shown in the local edition, because skill folders are on each person's computer.")
        a = self.actor(req)
        p = self._project(req, slug)
        folders = self._skill_folders(a, p)
        o = skills.overview(self.db, a, p, folders)
        self._skills_seen[p["id"]] = (time.time(), o["groups"])
        body, _, _ = self._head(req, p, "skills")
        ps, csrf = h(p["slug"]), req.state["csrf"]
        can_review = core.can(self.db, a, p, "review") and not p["archived_at"]
        by_id = {s.id: s for s in o["skills"]}

        n = len(o["groups"])
        scan = (ui.post_button(f"/p/{p['slug']}/skills/scan", "Count past sessions", csrf, cls="btn small")
                if folders and core.can(self.db, a, p, "import") else "")
        title = f'{ui.plural(n, "choice")} to make' if n else "No overlapping skills"
        body += (f'<div class="sechead"><div><h2>{title}</h2><p class="muted">Skills your agents can load, and the ones that seem to do '
                 f'the same job. Pick one and agents are told to use it. Nothing is deleted or switched off.</p></div>'
                 f'<div class="actions">{scan}</div></div>')

        ca, cb = by_id.get(req.query.get("a", "")), by_id.get(req.query.get("b", ""))
        if req.query.get("a") or req.query.get("b"):
            if not ca or not cb or ca is cb:
                body += '<div class="callout"><p>Choose two different skills to compare.</p></div>'
            elif not ca.agents & cb.agents:
                body += ('<div class="callout"><p>No agent loads both of these, so they never compete: '
                         f'<code>{h(ca.id)}</code> is for {h(" and ".join(skills.AGENT_NAME[x] for x in sorted(ca.agents)))} and '
                         f'<code>{h(cb.id)}</code> is for {h(" and ".join(skills.AGENT_NAME[x] for x in sorted(cb.agents)))}.</p></div>')
            else:
                body += self._skill_card(req, p, skills.compare([ca, cb]), 0, can_review)
        for i, g in enumerate(o["groups"], 1):
            body += self._skill_card(req, p, g, i, can_review)

        can_manage = core.can(self.db, a, p, "manage") and not p["archived_at"]
        roots = project_skills.roots(folders)
        body += self._project_skills_html(req, p, roots, o["skills"], can_manage)

        if o["decided"]:
            lis = ""
            for c in o["decided"]:
                names = " and ".join(f"<code>{h(m)}</code>" for m in c["members"])
                if c["chosen"]:
                    wait = "" if c["status"] == "approved" else " It still needs another person's approval."
                    txt = (f'<strong>Use <code>{h(c["chosen"])}</code></strong><br><span class="muted">Chosen between {names}. '
                           f'<a href="/d/{c["decision_id"]}">See the decision</a>.{wait}</span>')
                else:
                    txt = f'<strong>Keep all</strong><br><span class="muted">{names}</span>'
                if c["missing"]:
                    txt += f'<br><span class="muted">No longer installed: {h(", ".join(c["missing"]))}</span>'
                btn = ui.post_button(f"/p/{p['slug']}/skills/undo", "Undo", csrf, cls="btn small ghost", extra={"id": str(c["id"])},
                                     aria=f"Undo the choice between {' and '.join(c['members'])}") if can_review else ""
                lis += f"<li><div>{txt}</div>{btn}</li>"
            body += (f'<section class="card" aria-labelledby="skd-h"><h2 id="skd-h">Your choices</h2><ul class="conns">{lis}</ul></section>')

        def add(s):
            if not can_manage or not roots or s.where in ("project", "built in"):
                return ""
            return (f'<a class="btn small ghost" href="/p/{ps}/skills/share?skill={urllib.parse.quote(s.id)}">Add to project'
                    f'<span class="sr-only">: {h(s.id)}</span></a>')

        rows = ""
        for s in sorted(o["skills"], key=lambda s: (-s.sessions, s.id.lower())):
            use = f"{ui.plural(s.sessions, 'session')}, {ui.ago(s.last_used_at)}" if s.sessions else '<span class="muted">not yet</span>'
            rows += (f'<tr><td><code>{h(s.id)}</code></td><td>{h(" and ".join(skills.AGENT_NAME[x] for x in sorted(s.agents)))}</td>'
                     f'<td>{h(s.where)}</td><td>{use}</td><td>{add(s)}</td></tr>')
        for x in o["other"]:
            rows += (f'<tr><td><code>{h(x["name"])}</code></td><td>{h(skills.AGENT_NAME[x["agent"]])}</td><td>built in or from an app</td>'
                     f'<td>{ui.plural(x["sessions"], "session")}, {ui.ago(x["last_used_at"])}</td><td></td></tr>')
        opts = [("", "Choose a skill")] + [(s.id, s.id) for s in o["skills"]]
        where = ("" if folders else '<p class="muted">No folder is connected to this project yet, so only your personal skills are listed '
                 f'and use can\'t be counted. <a href="/p/{ps}/agents">Connect a folder</a>.</p>')
        if o["skills"] or o["other"]:
            body += f"""<section class="card" aria-labelledby="skc-h"><h2 id="skc-h">Compare any two</h2>
<p class="muted">Overlaps are found by comparing names and descriptions, so some are missed and some are wrong.</p>
<form method="get" action="/p/{ps}/skills" class="skcompare">{ui.select("a", "First skill", opts, req.query.get("a", ""))}
{ui.select("b", "Second skill", opts, req.query.get("b", ""))}<button class="btn" type="submit">Compare</button></form></section>
<details class="card more"{"" if n else " open"}><summary>All skills ({len(o["skills"]) + len(o["other"])})</summary>{where}
<div class="tablewrap" tabindex="0" role="region" aria-label="All skills"><table><thead><tr><th scope="col">Skill</th><th scope="col">Agent</th>
<th scope="col">From</th><th scope="col">Used in this project</th><th scope="col"><span class="sr-only">Add</span></th></tr></thead><tbody>{rows}</tbody></table></div></details>"""
        else:
            body += ui.empty_state("No skills found", "Claude Code loads skills from <code>~/.claude/skills</code> and Codex from "
                                   "<code>~/.agents/skills</code>. Neither has any yet.")
        return self.render(req, f"Skills · {p['name']}", body)

    # ---- project skills: copies kept in the repository, so teammates get them through git
    def _keep_dir(self):
        return Path(self.cfg.db_path).resolve().parent / "replaced-skills"

    def _skill_root(self, a, p, want: str):
        found = {str(r): r for r in project_skills.roots(self._skill_folders(a, p))}
        if want not in found:
            raise HTTPError(404, "That folder is not connected to this project.")
        return found[want]

    def _project_skills_html(self, req, p, roots, everything, can_manage: bool) -> str:
        ps, csrf = h(p["slug"]), req.state["csrf"]
        have = {(x, s.plugin) for s in everything for x in s.agents if s.plugin}
        out = ""
        for root in roots:
            rows, commit = "", []
            hidden = {"root": str(root)}
            for s in project_skills.status(root):
                name, notes, btns = s["name"], [], ""
                if s["state"] == "same":
                    pill, commit = '<span class="pill pill-ok">Codex and Claude Code</span>', commit + [name]
                elif s["state"] == "one":
                    has = next(iter(s["at"]))
                    other = "claude" if has == "codex" else "codex"
                    pill = f'<span class="pill pill-review">{skills.AGENT_NAME[has]} only</span>'
                    btns = (has, f"Add for {skills.AGENT_NAME[other]}")
                else:
                    pill = '<span class="pill pill-review">The two copies differ</span>'
                    notes.append("Codex and Claude Code are following different versions. Choose the one to keep for both.")
                if can_manage and s["state"] == "one":
                    btns = ui.post_button(f"/p/{p['slug']}/skills/sync", btns[1], csrf, cls="btn small",
                                          extra={**hidden, "name": name, "agent": btns[0]}, aria=f"{btns[1]}: {name}")
                elif can_manage and s["state"] == "differs":
                    btns = "".join(ui.post_button(f"/p/{p['slug']}/skills/sync", f"Keep {skills.AGENT_NAME[x]}'s", csrf, cls="btn small",
                                                  extra={**hidden, "name": name, "agent": x},
                                                  aria=f"Keep {skills.AGENT_NAME[x]}'s copy of {name}") for x in ("codex", "claude"))
                else:
                    btns = ""
                if s["ignored"]:
                    notes.append(f"git ignores {' and '.join(s['ignored'])}, so teammates won't get "
                                 f"{'it' if len(s['ignored']) == 2 else 'that copy'}. Change .gitignore first.")
                for x in s["personal"]:
                    notes.append("Claude Code uses your own, different skill with this name instead of the project's." if x == "claude"
                                 else "You also have your own, different skill with this name, so Codex sees both.")
                if can_manage:
                    btns += ui.post_button(f"/p/{p['slug']}/skills/remove", "Remove", csrf, cls="btn small ghost danger",
                                           extra={**hidden, "name": name}, aria=f"Remove {name} from the project")
                extra = "".join(f'<br><span class="muted">{h(n)}</span>' for n in notes)
                rows += f'<li><div><strong><code>{h(name)}</code></strong> {pill}{extra}</div>{btns}</li>'
            for w in project_skills.wanted_plugins(root):
                ok = (w["agent"], w["plugin"]) in have
                how = "" if ok else (f'Run <code>/plugin install {h(w["plugin"])}</code> in Claude Code. You may need to add its marketplace first.'
                                     if w["agent"] == "claude" else "Install it from the plugin list in Codex.")
                rm = ui.post_button(f"/p/{p['slug']}/skills/plugin", "Remove", csrf, cls="btn small ghost danger",
                                    extra={**hidden, "agent": w["agent"], "plugin": w["plugin"], "on": "0"},
                                    aria=f"Stop asking for {w['plugin']}") if can_manage else ""
                pill = '<span class="pill pill-ok">Installed</span>' if ok else '<span class="pill pill-review">Not installed here</span>'
                rows += (f'<li><div><strong><code>{h(w["plugin"])}</code></strong> {pill}<br><span class="muted">'
                         f'{skills.AGENT_NAME[w["agent"]]} plugin this project asks for. {how}</span></div>{rm}</li>')
            where = f'<h3><code>{h(skills.short_path(str(root / "x")))}</code></h3>' if len(roots) > 1 else ""
            out += where + (f'<ul class="conns">{rows}</ul>' if rows else
                            '<p class="muted">None yet. Open “All skills” below and press “Add to project” on one.</p>')
        if not roots:
            out = f'<p class="muted">Connect a code folder first. <a href="/p/{ps}/agents">Connect a folder</a></p>'
        return (f'<section class="card" id="project-skills" aria-labelledby="skp-h"><h2 id="skp-h">Project skills</h2>'
                f'<p class="muted">Kept in the repository for both Codex and Claude Code. Commit them, and everyone who pulls the project '
                f'has them, whichever agent they use.</p>{out}</section>')

    @route("GET", "/p/(?P<slug>[a-z0-9\\-]+)/skills/share")
    def skill_share_form(self, req, slug):
        if self.cfg.edition != "local":
            raise HTTPError(404)
        a, p = self.actor(req), self._project(req, slug)
        core.require(self.db, a, p, "manage")
        folders = self._skill_folders(a, p)
        roots = project_skills.roots(folders)
        everything = skills.inventory(folders)
        s = next((x for x in everything if x.id == req.query.get("skill", "")), None)
        if not s:
            raise HTTPError(404, "That skill is not installed any more.")
        ps, csrf = h(p["slug"]), req.state["csrf"]
        body = ui.page_header(f"Add {s.name} to the project", crumbs=[(f"/p/{p['slug']}/skills", "Skills")])
        pick = ui.select("root", "Project folder", [(str(r), skills.short_path(str(r / "x"))) for r in roots])
        back = f'<a class="btn ghost" href="/p/{ps}/skills">Cancel</a>'
        if not roots:
            return self.render(req, "Add a skill", body + f'<div class="card"><p>No code folder is connected to this project yet, so there '
                               f'is nowhere to put it.</p><p><a class="btn" href="/p/{ps}/agents">Connect a folder</a></p></div>')
        if s.plugin:
            agent = sorted(s.agents)[0]
            body += (f'<form class="card" method="post" action="/p/{ps}/skills/plugin">{ui.csrf_field(csrf)}'
                     f'<p>This skill comes with the {skills.AGENT_NAME[agent]} plugin <code>{h(s.plugin)}</code>. Plugins aren\'t copied: they '
                     f'update on their own and may not allow it. Instead, the project can list the plugin, and teammates who use Hard '
                     f'Decision see that they need it.</p><p class="muted">The list is saved in <code>{project_skills.PLUGIN_FILE}</code>, '
                     f'which you commit.</p>{pick}<input type="hidden" name="agent" value="{agent}">'
                     f'<input type="hidden" name="plugin" value="{h(s.plugin)}"><input type="hidden" name="on" value="1">'
                     f'<div class="actions"><button class="btn primary" type="submit">Ask teammates to install it</button>{back}</div></form>')
            return self.render(req, "Add a skill", body)
        r = project_skills.review(s, everything)
        if r["stop"]:
            items = "".join(f"<li>{h(x)}</li>" for x in r["stop"])
            body += f'<div class="card"><h2>This skill can\'t be added</h2><ul>{items}</ul>{back}</div>'
            return self.render(req, "Add a skill", body)
        notes = "".join(f"<li>{h(x)}</li>" for x in r["notes"])
        notes = f'<div class="callout"><div><strong>Check before you add it</strong><ul>{notes}</ul></div></div>' if notes else ""
        files = "".join(f"<li><code>{h(f)}</code></li>" for f in r["files"])
        folder = h(Path(s.path).parent.name)
        body += f"""{notes}<form class="card" method="post" action="/p/{ps}/skills/share">{ui.csrf_field(csrf)}
<input type="hidden" name="skill" value="{h(s.id)}">{pick}
<p>It is copied to <code>.agents/skills/{folder}</code> for Codex and <code>.claude/skills/{folder}</code> for Claude Code. Your own copy
stays as it is. Nothing is committed: you do that when you're ready.</p>
<details><summary>{ui.plural(len(r["files"]), "file")} to copy</summary><ul>{files}</ul></details>
<div class="actions"><button class="btn primary" type="submit">Add to project</button>{back}</div></form>"""
        return self.render(req, "Add a skill", body)

    @route("POST", "/p/(?P<slug>[a-z0-9\\-]+)/skills/(?P<what>share|sync|remove|plugin)")
    def skill_project_change(self, req, slug, what):
        a, p, back = self._skills_post(req, slug)
        root = self._skill_root(a, p, req.form.get("root", ""))
        name, agent = req.form.get("name", ""), req.form.get("agent", "")
        if what in ("sync", "plugin") and agent not in skills.AGENT_NAME:
            raise HTTPError(400, "Unknown agent.")
        if what == "share":
            everything = skills.inventory(self._skill_folders(a, p))
            s = next((x for x in everything if x.id == req.form.get("skill", "")), None)
            if not s:
                raise HTTPError(404, "That skill is not installed any more.")
            name = project_skills.share(self.db, a, p, root, s, everything, self._keep_dir())
            msg = f"{name} is in the project for Codex and Claude Code. Commit .agents/skills/{name} and .claude/skills/{name} to share it."
        elif what == "sync":
            project_skills.sync(self.db, a, p, root, name, agent, self._keep_dir())
            msg = f"Codex and Claude Code now have the same {name}. Commit the change to share it."
        elif what == "remove":
            project_skills.remove(self.db, a, p, root, name, self._keep_dir())
            msg = f"{name} was taken out of the project. A copy is in {skills.short_path(str(self._keep_dir() / 'x'))}."
        else:
            plugin, on = req.form.get("plugin", ""), req.form.get("on") == "1"
            if on and not any(s.plugin == plugin and agent in s.agents for s in skills.inventory([])):
                raise HTTPError(400, "That plugin is not installed here.")
            project_skills.want_plugin(self.db, a, p, root, agent, plugin, on)
            msg = f"The project now asks for {plugin}. Commit {project_skills.PLUGIN_FILE} to share it." if on else \
                f"The project no longer asks for {plugin}."
        self.flash(req, "ok", msg)
        return back

    def _skills_post(self, req, slug):
        if self.cfg.edition != "local":
            raise HTTPError(404)
        a, p = self.actor(req), self._project(req, slug)
        self._skills_seen.pop(p["id"], None)
        return a, p, redirect(f"/p/{p['slug']}/skills")

    @route("POST", "/p/(?P<slug>[a-z0-9\\-]+)/skills/choose")
    def skills_choose(self, req, slug):
        a, p, back = self._skills_post(req, slug)
        chosen = None if req.form.get("keep") else req.form.get("chosen", "")
        r = skills.pick(self.db, a, p, self._skill_folders(a, p), req.form_list("ids"), chosen)
        if chosen is None:
            msg = "Kept them all. You won't be asked about these again."
        elif r["status"] == "approved":
            msg = f"Agents will be told to use {chosen}, starting with their next session."
        else:
            msg = f"You chose {chosen}. Agents are told once another person approves it."
        self.flash(req, "ok", msg)
        return back

    @route("POST", "/p/(?P<slug>[a-z0-9\\-]+)/skills/undo")
    def skills_undo(self, req, slug):
        a, p, back = self._skills_post(req, slug)
        cid = req.form.get("id", "")
        skills.undo(self.db, a, p, int(cid) if cid.isdigit() else 0)
        self.flash(req, "ok", "Choice undone. If it had made a decision, that is now archived.")
        return back

    @route("POST", "/p/(?P<slug>[a-z0-9\\-]+)/skills/scan")
    def skills_scan(self, req, slug):
        a, p, back = self._skills_post(req, slug)
        r = skills.scan_history(self.db, a, p, self._skill_folders(a, p))
        self.flash(req, "ok", f"Counted skill use in {ui.plural(r['sessions'], 'past session')}. No suggestions were made.")
        return back

    @route("POST", "/p/(?P<slug>[a-z0-9\\-]+)/tokens")
    def project_token(self, req, slug):
        a = self.actor(req)
        p = self._project(req, slug)
        label = " ".join((req.form.get("label") or "").split())[:60] or f"{req.state['user']['name']}'s computer"
        scope = "write" if core.can(self.db, a, p, "create") else "read"
        raw = core.create_api_token(self.db, a, label, scope, p)
        return self.agents_page(req, slug, new_token=raw)

    @route("POST", "/p/(?P<slug>[a-z0-9\\-]+)/capture")
    def project_capture(self, req, slug):
        a = self.actor(req)
        p = self._project(req, slug)
        on = req.form.get("on") == "1"
        core.update_project_settings(self.db, a, p, auto_capture=int(on))
        self.flash(req, "ok", "Suggestions from finished sessions are on." if on else "Suggestions from finished sessions are off.")
        return redirect(f"/p/{slug}/agents")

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
                   "Requires an organization owner to record consent first (Team page).")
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
        body = self._head(req, p, "settings")[0] + err
        cap_help = ("In folders connected to this project, when a session ends or is compacted, its conversation is read on the "
                    "developer's computer. Only sentences that look like decisions are sent here as suggestions, with secrets removed, "
                    "and nothing reaches an agent until someone approves it." if self.cfg.multi_user else
                    "In folders linked to this project, when a session ends or is compacted, its conversation is scanned on this computer "
                    "and sentences that look like decisions are added as suggestions. Nothing is sent anywhere, and nothing reaches an "
                    "agent until someone approves it.")
        body += f"""<form method="post" action="/p/{h(p['slug'])}/settings" class="card stack"><h2>Project settings</h2>{ui.csrf_field(csrf)}
{ui.field("name", "Name", p['name'], required=True, maxlength=120)}
{ui.field("description", "Description", p['description'], textarea=True, rows=3, maxlength=1000)}
{ui.checkbox("require_distinct_reviewer", "Require a different person to approve than the one who last edited", bool(p['require_distinct_reviewer']))}
{ui.field("retention_days", "Delete unreviewed suggestions and rejected decisions after (days)", str(p['retention_days'] or ''), type="number", attrs='min="1" inputmode="numeric"', help="Leave blank to keep them until someone acts.")}
{ui.checkbox("auto_capture", "Suggest decisions from finished Claude Code and Codex sessions", bool(p['auto_capture']), help=cap_help)}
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
                   f'Hard Decision does not send email.</p><p><code class="token" data-copy>{h(invite_link)}</code></p></div>')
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
            return ui.post_button(f"/tokens/{t['id']}/revoke", "Disconnect", csrf, cls="btn small danger", aria=f"Disconnect {t['name']}")
        trs = "".join(f'<tr><td>{h(t["name"])}</td><td>{h(t["slug"] or "all projects")}</td><td>{h(t["scope"])}</td>'
                      f'<td>{ui.when(t["last_used_at"]) or "never"}</td><td>{revoke(t)}</td></tr>'
                      for t in toks)
        body += (f'<section class="card" aria-labelledby="tok-h"><h2 id="tok-h">Connected computers and API tokens</h2>'
                 + (f'<div class="tablewrap"><table><thead><tr><th scope="col">Name</th><th scope="col">Project</th><th scope="col">Scope</th>'
                    f'<th scope="col">Last used</th><th scope="col"><span class="sr-only">Actions</span></th></tr></thead><tbody>{trs}</tbody></table></div>'
                    if toks else '<p class="muted">No active tokens. Each connected computer gets one, from a project\'s Connect section.</p>') + "</section>")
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
        self.flash(req, "ok", "Disconnected. That token no longer works.")
        return redirect(self._back(req, "/org"))

    @route("GET", "/org/export\\.json")
    def org_export(self, req):
        data = core.export_org(self.db, self.actor(req))
        resp = Response(json.dumps(data, indent=2, default=str), 200, "application/json")
        resp.headers.append(("Content-Disposition", 'attachment; filename="hard-decision-export.json"'))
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
<p class="muted">Payments are handled by Stripe Checkout. Hard Decision never sees card details.</p></div>"""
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

    @route("GET", "/api/v1/projects/(?P<slug>[a-z0-9\\-]+)/capture", api=True)
    def api_capture_state(self, req, slug):
        """Asked by a developer's computer before it scans a finished session: does this project want suggestions?"""
        actor, token = self._api_actor(req)
        p = self._api_project(actor, token, slug)
        return json_response({"enabled": bool(p["auto_capture"]) and not p["archived_at"],
                              "can_submit": token["scope"] == "write"})

    @route("POST", "/api/v1/projects/(?P<slug>[a-z0-9\\-]+)/suggestions", api=True)
    def api_suggestions(self, req, slug):
        actor, token = self._api_actor(req)
        if token["scope"] != "write":
            raise HTTPError(403, "This token is read-only.")
        p = self._api_project(actor, token, slug)
        return json_response(importers.add_remote_suggestions(self.db, actor, p, req.form))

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
