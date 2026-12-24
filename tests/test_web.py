"""The web app over real HTTP: authentication, CSRF, headers, review flow, API and webhooks."""
import http.cookiejar
import json
import re
import urllib.error
import urllib.parse
import urllib.request

import pytest

from conftest import FIXTURES
from hard_decision import billing, core
from hard_decision.db import connect


class Client:
    def __init__(self, base):
        self.base = base
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar), _NoRedirect())
        self.csrf = ""

    def req(self, method, path, data=None, headers=None, raw=None, follow=True):
        body = raw
        hdrs = dict(headers or {})
        if data is not None:
            body = urllib.parse.urlencode(data).encode()
            hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
        r = urllib.request.Request(self.base + path, data=body, method=method, headers=hdrs)
        try:
            resp = self.opener.open(r)
            status, text, h = resp.status, resp.read().decode(), resp.headers
        except urllib.error.HTTPError as e:
            status, text, h = e.code, e.read().decode(), e.headers
        if follow and status in (302, 303) and h.get("Location", "").startswith("/"):
            return self.req("GET", h["Location"])
        m = re.search(r'name="csrf" value="([^"]+)"', text)
        if m:
            self.csrf = m.group(1)
        return status, text, h

    def get(self, path, **kw):
        return self.req("GET", path, **kw)

    def post(self, path, data=None, **kw):
        data = dict(data or {})
        data.setdefault("csrf", self.csrf)
        return self.req("POST", path, data, **kw)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


def setup_admin(url, app, email="admin@team.test"):
    c = Client(url)
    c.get("/setup")
    st, text, _ = c.post("/setup", {"setup_token": app.setup_token, "name": "Ada", "email": email,
                                    "password": "correct horse battery", "org_name": "Team"})
    assert st == 200 and "Projects" in text, text[:500]
    return c


def test_security_headers_and_health(server):
    url, _ = server(edition="selfhost")
    st, body, h = Client(url).get("/healthz")
    assert st == 200 and json.loads(body)["ok"]
    for k in ("Content-Security-Policy", "X-Frame-Options", "X-Content-Type-Options", "Referrer-Policy"):
        assert h.get(k), k
    assert "frame-ancestors 'none'" in h["Content-Security-Policy"]


def test_setup_requires_token_and_runs_once(server):
    url, app = server(edition="selfhost")
    c = Client(url)
    assert "Set up Hard Decision" in c.get("/login")[1]  # redirected to setup
    st, text, _ = c.post("/setup", {"setup_token": "wrong", "name": "x", "email": "x@x.test", "password": "correct horse battery", "org_name": "T"})
    assert st == 400 and "not correct" in text
    setup_admin(url, app)
    st, _, _ = Client(url).get("/setup", follow=False)
    assert st == 303  # setup is closed once an admin exists


def test_selfhost_signup_closed_and_login_errors(server):
    url, app = server(edition="selfhost")
    setup_admin(url, app)
    c = Client(url)
    assert c.get("/signup")[0] == 404
    c.get("/login")
    st, text, _ = c.post("/login", {"email": "admin@team.test", "password": "wrong password"})
    assert st == 400 and "incorrect" in text


def test_login_throttling(server):
    url, app = server(edition="selfhost")
    setup_admin(url, app)
    c = Client(url)
    c.get("/login")
    for _ in range(8):
        c.post("/login", {"email": "admin@team.test", "password": "nope nope nope"})
    st, text, _ = c.post("/login", {"email": "admin@team.test", "password": "correct horse battery"})
    assert "Too many attempts" in text


def test_csrf_and_cross_site_posts_refused(server):
    url, app = server(edition="selfhost")
    c = setup_admin(url, app)
    st, text, _ = c.req("POST", "/projects/new", {"name": "x", "csrf": "forged"})
    assert st == 403
    st, text, _ = c.req("POST", "/projects/new", {"name": "x", "csrf": c.csrf}, headers={"Origin": "https://evil.example"})
    assert st == 403
    c.get("/projects/new")
    st, text, _ = c.post("/projects/new", {"name": "Legit"})
    assert st == 200 and "Legit" in text


def test_unauthenticated_pages_redirect_to_login(server):
    url, _ = server(edition="selfhost")
    st, _, h = Client(url).get("/p/anything", follow=False)
    assert st == 303 and h["Location"].startswith("/login")


def test_review_flow_and_agent_preview(server):
    url, app = server(edition="selfhost")
    c = setup_admin(url, app)
    c.get("/projects/new")
    c.post("/projects/new", {"name": "Shop"})
    c.get("/p/shop/new")
    st, text, _ = c.post("/p/shop/new", {"text": "Use PostgreSQL 16", "source": "Chat 2026-12-19 #4",
                                         "excerpt": "we will use postgres, token sk-ant-abcdefghijklmnop"})
    assert "Pending review" in text and "[REDACTED:anthropic-key]" in text and "Source unverified" in text
    did = re.search(r"Decision #(\d+)", text).group(1)
    assert "Use PostgreSQL 16" not in c.get("/p/shop/agents")[1].split("Exactly what agents receive now")[1].split("</pre>")[0]
    c.post(f"/d/{did}/approve")
    preview = c.get("/p/shop/agents")[1]
    assert "Use PostgreSQL 16" in preview.split("Exactly what agents receive now")[1]
    c.get(f"/d/{did}/edit")
    st, text, _ = c.post(f"/d/{did}/edit", {"text": "Use PostgreSQL 17", "rationale": ""})
    assert "Pending review" in text
    preview = c.get("/p/shop/agents")[1].split("Exactly what agents receive now")[1].split("</pre>")[0]
    assert "PostgreSQL 17" not in preview and "no approved decisions" in preview
    md = c.get("/p/shop/export.md")[1]
    assert "Approved project decisions" in md


def test_upload_import(server):
    url, app = server(edition="selfhost")
    c = setup_admin(url, app)
    c.get("/projects/new")
    c.post("/projects/new", {"name": "Shop"})
    c.get("/p/shop/import")
    boundary = "----dltest"
    data = (FIXTURES / "codex_rollout.jsonl").read_bytes()
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="csrf"\r\n\r\n{c.csrf}\r\n'.encode(),
             f'--{boundary}\r\nContent-Disposition: form-data; name="format"\r\n\r\nauto\r\n'.encode(),
             f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="rollout.jsonl"\r\nContent-Type: application/json\r\n\r\n'.encode()
             + data + b"\r\n", f"--{boundary}--\r\n".encode()]
    st, text, _ = c.req("POST", "/p/shop/import", raw=b"".join(parts), headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    assert st == 200 and "2 suggestion(s) added" in text and "React 19" in text and "Suggested" in text


def test_tenant_isolation_over_http(server):
    url, app = server(edition="hosted", allow_signup=True)
    a = Client(url)
    a.get("/signup")
    a.post("/signup", {"name": "A", "email": "a@a.test", "password": "correct horse battery", "org_name": "Org A"})
    a.get("/projects/new")
    a.post("/projects/new", {"name": "Secret"})
    a.get("/p/secret/new")
    _, text, _ = a.post("/p/secret/new", {"text": "Org A internal decision", "source": "x"})
    did = re.search(r"Decision #(\d+)", text).group(1)
    b = Client(url)
    b.get("/signup")
    b.post("/signup", {"name": "B", "email": "b@b.test", "password": "correct horse battery", "org_name": "Org B"})
    for path in (f"/d/{did}", f"/d/{did}/edit", "/p/secret", "/p/secret/agents", "/p/secret/export.json"):
        st, text, _ = b.get(path)
        assert st == 404 and "Org A internal" not in text, path
    b.get("/")
    for path in (f"/d/{did}/approve", f"/d/{did}/delete", "/p/secret/delete"):
        st, _, _ = b.post(path, {"confirm": "secret"})
        assert st == 404, path
    st, text, _ = a.get(f"/d/{did}")
    assert st == 200 and "Pending review" in text


def test_api_token_access(server, tmp_path):
    url, app = server(edition="selfhost")
    c = setup_admin(url, app)
    c.get("/projects/new")
    c.post("/projects/new", {"name": "Shop"})
    c.post("/projects/new", {"name": "Other"})
    db = connect(app.cfg.db_path)
    owner = core.actor_for(db, 1, 1)
    p = core.get_project(db, owner, "shop")
    d = core.create_decision(db, owner, p, "API decision", source={"label": "x"})
    core.review_decision(db, owner, d, True)
    read = core.create_api_token(db, owner, "r", "read", p)
    write = core.create_api_token(db, owner, "w", "write", p)

    def call(method, path, token=None, body=None):
        r = urllib.request.Request(url + path, method=method, data=json.dumps(body).encode() if body else None,
                                   headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})})
        try:
            resp = urllib.request.urlopen(r)
            return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    assert call("GET", "/api/v1/projects/shop/context")[0] == 401
    assert call("GET", "/api/v1/projects/shop/context", "dlt_bogus")[0] == 401
    st, payload = call("GET", "/api/v1/projects/shop/context", read)
    assert st == 200 and [x["text"] for x in payload["decisions"]] == ["API decision"]
    assert call("GET", "/api/v1/projects/other/context", read)[0] == 404  # token is scoped to one project
    assert call("POST", "/api/v1/projects/shop/decisions", read, {"text": "x", "source": "y"})[0] == 403
    st, out = call("POST", "/api/v1/projects/shop/decisions", write, {"text": "Synced decision", "source": "laptop"})
    assert st == 201 and out["status"] == "pending"
    st, payload = call("GET", "/api/v1/projects/shop/context", read)
    assert [x["text"] for x in payload["decisions"]] == ["API decision"]  # submitted items still need review


def test_local_edition_requires_private_link_and_localhost(server):
    url, app = server(edition="local")
    c = Client(url)
    st, _, h = c.get("/", follow=False)
    assert st == 303 and h["Location"] == "/local-help"
    assert c.get("/local-login?token=wrong")[0] == 403
    st, text, _ = c.get(f"/local-login?token={app.local_login_token}")
    assert st == 200 and "Projects" in text
    st, _, _ = c.get("/", headers={"Host": "attacker.example"})
    assert st == 403  # DNS-rebinding protection


def test_hosted_billing_webhook_endpoint(server):
    url, app = server(edition="hosted", allow_signup=True, billing_provider="stripe", stripe_secret_key="sk_test_x1234567890",
                      stripe_webhook_secret="whsec_abcdefghij", stripe_price_id="price_1")
    c = Client(url)
    c.get("/signup")
    c.post("/signup", {"name": "A", "email": "a@a.test", "password": "correct horse battery", "org_name": "Org A"})
    payload = json.dumps({"id": "evt_http_1", "type": "checkout.session.completed", "livemode": False,
                          "data": {"object": {"mode": "subscription", "metadata": {"org_id": "1"}, "customer": "cus_1", "subscription": "sub_1"}}}).encode()

    def hook(sig):
        r = urllib.request.Request(url + "/webhooks/stripe", data=payload, method="POST", headers={"Stripe-Signature": sig, "Content-Type": "application/json"})
        try:
            resp = urllib.request.urlopen(r)
            return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    assert hook("t=1,v1=bad")[0] == 400
    assert hook(billing.sign_stripe_payload(payload, "whsec_abcdefghij")) == (200, {"result": "Subscription activated."})
    assert hook(billing.sign_stripe_payload(payload, "whsec_abcdefghij"))[1]["result"] == "Duplicate event ignored."
    st, text, _ = c.get("/org/billing")
    assert st == 200 and "Test mode" in text and "Cancel subscription" in text


def test_selfhost_has_no_billing_routes(server):
    url, app = server(edition="selfhost")
    c = setup_admin(url, app)
    assert c.get("/org/billing")[0] == 404
    r = urllib.request.Request(url + "/webhooks/stripe", data=b"{}", method="POST")
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(r)
    assert e.value.code == 404


def test_affiliate_link_only_when_configured(server):
    url, _ = server(edition="selfhost")
    text = Client(url).get("/self-hosting")[1]
    assert "Hostinger" not in text and "affiliate" not in text.lower()
    url2, _ = server(edition="selfhost", hostinger_affiliate_url="https://example.com/ref/123")
    text = Client(url2).get("/self-hosting")[1]
    assert 'rel="sponsored noopener"' in text and "Disclosure" in text and "not affiliated with or endorsed by Hostinger" in text
    url3, _ = server(edition="selfhost", hostinger_affiliate_url="javascript:alert(1)")
    assert "javascript:" not in Client(url3).get("/self-hosting")[1]


def test_html_escaping(server):
    url, app = server(edition="selfhost")
    c = setup_admin(url, app)
    c.get("/projects/new")
    c.post("/projects/new", {"name": "Shop"})
    c.get("/p/shop/new")
    _, text, _ = c.post("/p/shop/new", {"text": "<script>alert(1)</script>", "source": "<img src=x onerror=alert(1)>"})
    assert "<script>alert(1)</script>" not in text and "&lt;script&gt;" in text
    assert "<img src=x" not in text


def test_every_page_links_to_source_code(server):
    url, _ = server(edition="selfhost")
    text = Client(url).get("/about")[1]
    assert '<a href="https://github.com/RaitonGG/hard-decision">Source code</a> (AGPL-3.0)' in text
    url2, _ = server(edition="selfhost", source_url="https://example.com/my-fork")
    assert 'href="https://example.com/my-fork"' in Client(url2).get("/about")[1]
    url3, _ = server(edition="selfhost", source_url="javascript:alert(1)")
    text3 = Client(url3).get("/about")[1]
    assert "javascript:" not in text3 and "AGPL-3.0" in text3


def test_busy_port_is_reported_or_skipped(monkeypatch):
    import socket
    from hard_decision.web import server as srv
    monkeypatch.delenv("DL_PORT", raising=False)
    monkeypatch.delenv("PORT", raising=False)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        busy = s.getsockname()[1]
        monkeypatch.setenv("DL_PORT", str(busy))
        with pytest.raises(SystemExit, match=f"Port {busy} is already in use"):
            srv.choose_port("127.0.0.1", None, "local")
        monkeypatch.delenv("DL_PORT")
        monkeypatch.setattr(srv, "_port_free", lambda h, p: p != 8765)
        assert srv.choose_port("127.0.0.1", None, "local") == 8766
        with pytest.raises(SystemExit):
            srv.choose_port("127.0.0.1", None, "selfhost")


def test_capture_switch_in_project_settings_and_setup_command_on_agents_page(server):
    url, app = server(edition="local")
    c = Client(url)
    c.get(f"/local-login?token={app.local_login_token}")
    c.get("/projects/new")
    c.post("/projects/new", {"name": "Potato"})
    st, text, _ = c.get("/p/potato/settings")
    assert st == 200 and 'name="auto_capture"' in text and "Nothing is sent anywhere" in text
    assert 'id="f-auto_capture" name="auto_capture" value="1" aria' in text  # off by default
    c.post("/p/potato/settings", {"name": "Potato", "auto_capture": "1"})
    st, text, _ = c.get("/p/potato/settings")
    assert 'name="auto_capture" value="1" checked' in text
    st, text, _ = c.get("/p/potato/agents")
    assert 'hard-decision setup --name &quot;Potato&quot;' in text and "Suggestions from finished sessions are on" in text
    assert "Or ask your agent to do it" in text and "raw.githubusercontent.com/RaitonGG/hard-decision/main/INSTALL.md" in text


def test_bulk_approve_and_reject_selected_and_reject_all_shown(server):
    url, app = server(edition="local")
    c = Client(url)
    c.get(f"/local-login?token={app.local_login_token}")
    c.get("/projects/new")
    c.post("/projects/new", {"name": "Bulk"})
    c.post("/projects/new", {"name": "Other"})
    for i in range(5):
        c.get("/p/bulk/new")
        c.post("/p/bulk/new", {"text": f"Decision number {i} about the billing service", "source": "test"})
    c.get("/p/other/new")
    c.post("/p/other/new", {"text": "A decision in another project entirely", "source": "test"})
    st, text, _ = c.get("/p/bulk")
    assert 'id="bulk"' in text and text.count('name="ids"') == 5 and "Reject all 5 shown" in text
    csrf = re.search(r'name="csrf" value="([^"]+)"', text).group(1)
    ids = sorted(int(x) for x in re.findall(r'name="ids" value="(\d+)"', text))
    other = 6
    # Several values for "ids", including one from another project, which must be ignored.
    body = urllib.parse.urlencode([("csrf", csrf), ("action", "approve"), ("back", "/p/bulk"),
                                   ("ids", ids[0]), ("ids", ids[1]), ("ids", other)])
    st, text, _ = c.req("POST", "/p/bulk/bulk", raw=body.encode(), headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert st == 200 and "2 decision(s) approved" in text
    st, text, _ = c.get("/p/bulk?view=approved")
    assert text.count("dcard") == 2
    st, text, _ = c.get("/p/bulk")
    csrf = re.search(r'name="csrf" value="([^"]+)"', text).group(1)
    shown = re.search(r'name="shown" value="([^"]+)"', text).group(1)
    assert len(shown.split(",")) == 3
    st, text, _ = c.post("/p/bulk/bulk", {"csrf": csrf, "action": "reject-shown", "shown": shown + f",{other}", "back": "/p/bulk"})
    assert "3 decision(s) rejected" in text, re.findall(r'class="flash[^"]*"[^>]*>([^<]*)', text)
    assert 'Review <span class="tabcount">0</span>' in text and "Nothing to review" in text
    st, text, _ = c.get("/p/bulk?view=rejected")
    assert "Rejected <span class=tabcount>3</span>" in text and text.count('class="dcard') == 3
    st, text, _ = c.get("/p/other")
    assert "A decision in another project entirely" in text and "status-pending" in text


# ---------------------------------------------------------------- finding your way: front page, first project, connecting

def test_signed_out_visitor_sees_what_the_product_is(server):
    url, app = server(edition="hosted", allow_signup=True)
    c = Client(url)
    assert "Set up Hard Decision" in c.get("/")[1]  # before the first account exists, the front page is setup
    setup_admin(url, app)
    st, text, _ = Client(url).get("/")
    assert st == 200 and "How a team uses it" in text and 'href="/signup"' in text and 'href="/login"' in text
    url2, app2 = server(edition="selfhost")
    setup_admin(url2, app2)
    text = Client(url2).get("/")[1]
    assert "Ask a teammate for an invitation link" in text and 'href="/signup"' not in text


def test_new_team_is_walked_from_first_project_to_connecting(server):
    url, app = server(edition="selfhost")
    c = setup_admin(url, app)
    st, text, _ = c.get("/")
    assert "Start with one codebase" in text and 'action="/projects/new"' in text and 'name="auto_capture" value="1" checked' in text
    st, text, _ = c.post("/projects/new", {"name": "Shop", "auto_capture": "1"})
    assert "Get this project going" in text and 'href="/p/shop/agents"' in text and "arrive here as suggestions" in text
    assert 'name="auto_capture" value="1" checked' in c.get("/p/shop/settings")[1]
    # Once there is something in the project, the checklist gives way to the review list.
    c.get("/p/shop/new")
    text = c.post("/p/shop/new", {"text": "Use pnpm, not npm", "source": "standup"})[1]
    text = c.get("/p/shop")[1]
    assert "Get this project going" not in text and "1 decision waiting for you" in text
    assert "No agent connected" in c.get("/")[1]


def test_connect_page_creates_a_token_and_shows_the_computer_as_connected(server):
    url, app = server(edition="selfhost")
    c = setup_admin(url, app)
    c.post("/projects/new", {"name": "Shop"})
    st, text, _ = c.get("/p/shop/agents")
    assert "Nothing is connected yet" in text and f"hard-decision connect {url}/p/shop" in text
    assert "Turn on suggestions" in text  # the project was created without them
    st, text, _ = c.post("/p/shop/capture", {"on": "1"})
    assert "Suggestions from finished sessions are on." in text and "Turn off" in text
    st, text, _ = c.post("/p/shop/tokens", {"label": "Ada's laptop"})
    token = re.search(r'<code class="token">(dlt_[^<]+)</code>', text).group(1)
    assert "shown only this once" in text and "Ada&#x27;s laptop" in text and "not used yet" in text
    r = urllib.request.Request(url + "/api/v1/projects/shop/capture", headers={"Authorization": f"Bearer {token}"})
    assert json.loads(urllib.request.urlopen(r).read()) == {"enabled": True, "can_submit": True}
    st, text, _ = c.get("/p/shop/agents")
    assert "last used" in text and "not used yet" not in text and token not in text
    assert "No agent connected" not in c.get("/")[1]
    tid = re.search(r'action="/tokens/(\d+)/revoke"', text).group(1)
    st, text, _ = c.post(f"/tokens/{tid}/revoke", {"back": "/p/shop/agents"})
    assert "Nothing is connected yet" in text
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(r)
    assert e.value.code == 401


def test_one_search_covers_every_state(server):
    url, app = server(edition="selfhost")
    c = setup_admin(url, app)
    c.post("/projects/new", {"name": "Shop"})
    for i, word in enumerate(("alpha", "beta", "gamma"), 1):
        c.get("/p/shop/new")
        c.post("/p/shop/new", {"text": f"Billing rule {word} applies to invoices", "source": "t"})
    c.post("/d/1/approve")
    c.post("/d/2/reject")
    text = c.get("/p/shop?q=Billing")[1]
    assert "3 results for" in text and all(w in text for w in ("alpha", "beta", "gamma"))
    assert "No decisions match your search." in c.get("/p/shop?q=zebra")[1]
