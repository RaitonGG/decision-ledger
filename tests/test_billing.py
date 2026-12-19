"""Billing: test-mode guard, checkout and cancellation requests, verified idempotent webhooks, plan limits."""
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from conftest import free_port
from decision_ledger import billing, config, core

SECRET = "whsec_testsecret123456"


def hosted(**kw):
    base = dict(edition="hosted", billing_provider="stripe", stripe_secret_key="sk_test_abc123456789",
                stripe_webhook_secret=SECRET, stripe_price_id="price_test_1")
    base.update(kw)
    return config.load(**base)


def event(eid, etype, obj, livemode=False):
    return json.dumps({"id": eid, "type": etype, "livemode": livemode, "data": {"object": obj}}).encode()


def send(db, cfg, payload, secret=SECRET, ts=None):
    return billing.handle_stripe_webhook(db, cfg, payload, billing.sign_stripe_payload(payload, secret, ts))


@pytest.fixture
def org(db, team):
    return team["org_a"]


def test_signature_verification():
    body = b'{"id":"evt_1"}'
    hdr = billing.sign_stripe_payload(body, SECRET)
    billing.verify_stripe_signature(body, hdr, SECRET)
    with pytest.raises(billing.SignatureError):
        billing.verify_stripe_signature(body + b" ", hdr, SECRET)
    with pytest.raises(billing.SignatureError):
        billing.verify_stripe_signature(body, hdr, "whsec_other")
    with pytest.raises(billing.SignatureError):
        billing.verify_stripe_signature(body, billing.sign_stripe_payload(body, SECRET, ts=int(time.time()) - 3600), SECRET)
    with pytest.raises(billing.SignatureError):
        billing.verify_stripe_signature(body, "v1=abc", SECRET)
    with pytest.raises(billing.SignatureError):
        billing.verify_stripe_signature(body, hdr, "")
    # Stripe may send several v1 signatures during secret rotation.
    t, v = hdr.split(",")
    billing.verify_stripe_signature(body, f"{t},v1=deadbeef,{v}", SECRET)


def test_checkout_completed_activates_and_is_idempotent(db, org):
    cfg = hosted()
    p = event("evt_1", "checkout.session.completed", {"mode": "subscription", "client_reference_id": str(org),
                                                       "metadata": {"org_id": str(org)}, "customer": "cus_1", "subscription": "sub_1"})
    assert send(db, cfg, p) == (200, "Subscription activated.")
    row = db.execute("SELECT * FROM orgs WHERE id=?", (org,)).fetchone()
    assert (row["plan"], row["subscription_status"], row["billing_customer_id"], row["subscription_id"]) == ("team", "active", "cus_1", "sub_1")
    db.execute("UPDATE orgs SET plan='changed' WHERE id=?", (org,))
    assert send(db, cfg, p) == (200, "Duplicate event ignored.")
    assert db.execute("SELECT plan FROM orgs WHERE id=?", (org,)).fetchone()["plan"] == "changed"
    assert db.execute("SELECT count(*) FROM billing_events").fetchone()[0] == 1


def test_bad_signature_changes_nothing(db, org):
    cfg = hosted()
    p = event("evt_x", "checkout.session.completed", {"mode": "subscription", "metadata": {"org_id": str(org)}, "customer": "c", "subscription": "s"})
    status, _ = send(db, cfg, p, secret="whsec_wrong")
    assert status == 400
    assert db.execute("SELECT count(*) FROM billing_events").fetchone()[0] == 0
    assert db.execute("SELECT plan FROM orgs WHERE id=?", (org,)).fetchone()["plan"] == "free"


def test_live_events_refused_without_owner_approval(db, org):
    p = event("evt_live", "checkout.session.completed", {"mode": "subscription", "metadata": {"org_id": str(org)}}, livemode=True)
    assert send(db, hosted(), p)[0] == 400


def test_subscription_lifecycle(db, org):
    cfg = hosted()
    send(db, cfg, event("e1", "checkout.session.completed", {"mode": "subscription", "metadata": {"org_id": str(org)},
                                                              "customer": "cus_1", "subscription": "sub_1"}))
    end = int(time.time()) + 30 * 86400
    send(db, cfg, event("e2", "customer.subscription.updated", {"id": "sub_1", "customer": "cus_1", "status": "active",
                                                                 "cancel_at_period_end": True, "current_period_end": end}))
    row = db.execute("SELECT * FROM orgs WHERE id=?", (org,)).fetchone()
    assert row["cancel_at_period_end"] == 1 and row["current_period_end"] == end and billing.org_is_paid(row)
    send(db, cfg, event("e3", "invoice.payment_failed", {"customer": "cus_1"}))
    assert db.execute("SELECT subscription_status FROM orgs WHERE id=?", (org,)).fetchone()[0] == "past_due"
    send(db, cfg, event("e4", "customer.subscription.deleted", {"id": "sub_1", "customer": "cus_1", "status": "canceled"}))
    row = db.execute("SELECT * FROM orgs WHERE id=?", (org,)).fetchone()
    assert (row["plan"], row["subscription_status"]) == ("free", "canceled") and not billing.org_is_paid(row)


def test_event_cannot_move_billing_to_another_tenant(db, team):
    cfg = hosted()
    a, b = team["org_a"], team["org_b"]
    send(db, cfg, event("e1", "checkout.session.completed", {"mode": "subscription", "metadata": {"org_id": str(a)},
                                                              "customer": "cus_A", "subscription": "sub_A"}))
    # An event naming org A but carrying another customer is ignored.
    status, msg = send(db, cfg, event("e2", "customer.subscription.deleted", {"id": "sub_A", "customer": "cus_B",
                                                                               "metadata": {"org_id": str(a)}}))
    assert status == 200 and "No matching organization" in msg
    assert db.execute("SELECT subscription_status FROM orgs WHERE id=?", (a,)).fetchone()[0] == "active"
    # Org B is untouched by org A's events.
    assert db.execute("SELECT plan FROM orgs WHERE id=?", (b,)).fetchone()[0] == "free"
    # An update for a different subscription id on the same customer is ignored.
    status, msg = send(db, cfg, event("e3", "customer.subscription.updated", {"id": "sub_OTHER", "customer": "cus_A", "status": "canceled"}))
    assert "different subscription" in msg


def test_unknown_org_ignored(db, org):
    assert "No matching" in send(db, hosted(), event("e9", "customer.subscription.updated", {"id": "s", "customer": "cus_nobody"}))[1]


def test_config_guards():
    assert any("live Stripe key" in p for p in hosted(stripe_secret_key="sk_live_x").validate())
    assert not hosted(stripe_secret_key="sk_live_x", billing_allow_live=True).validate()
    assert any("hosted edition" in p for p in config.load(edition="selfhost", billing_provider="stripe").validate())
    assert any("DL_STRIPE_WEBHOOK_SECRET" in p for p in hosted(stripe_webhook_secret="").validate())
    with pytest.raises(billing.BillingError):
        billing.Stripe(hosted(stripe_secret_key="sk_live_x"))


def test_selfhost_and_local_have_no_billing_or_limits(db, team):
    for ed in ("local", "selfhost"):
        cfg = config.load(edition=ed)
        assert not cfg.billing_enabled
        assert billing.make_limit_checker(cfg) is None
        assert billing.provider(cfg) is None
    for i in range(5):
        core.create_project(db, team["owner"], f"Unlimited {i}", check_limit=None)


def test_free_plan_limits_in_hosted(db, team):
    cfg = hosted(free_max_projects=1)
    check = billing.make_limit_checker(cfg)
    with pytest.raises(core.LimitReached):
        core.create_project(db, team["owner"], "Second", check_limit=check)  # Alpha already exists
    db.execute("UPDATE orgs SET subscription_status='active' WHERE id=?", (team["org_a"],))
    core.create_project(db, team["owner"], "Second", check_limit=check)


class FakeStripe(BaseHTTPRequestHandler):
    requests = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        FakeStripe.requests.append({"path": self.path, "headers": dict(self.headers), "form": urllib.parse.parse_qs(body.decode())})
        if self.path == "/v1/checkout/sessions":
            out = {"id": "cs_test_1", "url": "https://checkout.stripe.com/c/pay/cs_test_1"}
        else:
            out = {"id": self.path.rsplit("/", 1)[-1], "cancel_at_period_end": True}
        data = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


@pytest.fixture
def fake_stripe():
    FakeStripe.requests = []
    port = free_port()
    srv = HTTPServer(("127.0.0.1", port), FakeStripe)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{port}"
    srv.shutdown()


def test_checkout_and_cancel_requests(db, org, fake_stripe):
    cfg = hosted(stripe_api_base=fake_stripe)
    prov = billing.Stripe(cfg)
    assert prov.test_mode
    o = db.execute("SELECT * FROM orgs WHERE id=?", (org,)).fetchone()
    url = prov.create_checkout(o, "owner@a.test", "https://ledger.example")
    assert url.startswith("https://checkout.stripe.com/")
    req = FakeStripe.requests[0]
    f = {k: v[0] for k, v in req["form"].items()}
    assert f["mode"] == "subscription" and f["line_items[0][price]"] == "price_test_1"
    assert f["client_reference_id"] == str(org) and f["metadata[org_id]"] == str(org)
    assert f["success_url"].startswith("https://ledger.example/org/billing")
    assert req["headers"]["Authorization"] == "Bearer sk_test_abc123456789"
    assert req["headers"]["Idempotency-Key"].startswith(f"checkout-{org}-")
    with pytest.raises(billing.BillingError):
        prov.cancel(o)
    db.execute("UPDATE orgs SET subscription_id='sub_9' WHERE id=?", (org,))
    prov.cancel(db.execute("SELECT * FROM orgs WHERE id=?", (org,)).fetchone())
    last = FakeStripe.requests[-1]
    assert last["path"] == "/v1/subscriptions/sub_9" and last["form"]["cancel_at_period_end"] == ["true"]


def test_provider_errors_are_reported(db, org):
    cfg = hosted(stripe_api_base="http://127.0.0.1:1")
    o = db.execute("SELECT * FROM orgs WHERE id=?", (org,)).fetchone()
    with pytest.raises(billing.BillingError, match="Could not reach"):
        billing.Stripe(cfg).create_checkout(o, None, "https://x")


def test_yearly_checkout_uses_the_yearly_price(db, org, fake_stripe):
    o = db.execute("SELECT * FROM orgs WHERE id=?", (org,)).fetchone()
    with pytest.raises(billing.BillingError, match="Yearly billing is not available"):
        billing.Stripe(hosted(stripe_api_base=fake_stripe)).create_checkout(o, None, "https://x", interval="year")
    prov = billing.Stripe(hosted(stripe_api_base=fake_stripe, stripe_price_id_yearly="price_test_year"))
    with pytest.raises(billing.BillingError, match="Unknown billing interval"):
        prov.create_checkout(o, None, "https://x", interval="week")
    prov.create_checkout(o, None, "https://x", interval="year")
    req = FakeStripe.requests[-1]
    assert req["form"]["line_items[0][price]"] == ["price_test_year"]
    assert "-year-" in req["headers"]["Idempotency-Key"]
