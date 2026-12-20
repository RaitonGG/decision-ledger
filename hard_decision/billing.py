"""Optional subscription billing for the hosted edition.

The local and self-hosted editions never import a provider or enforce plan limits.
Stripe is implemented over its REST API (no SDK). Live keys are refused unless the
operator sets DL_BILLING_ALLOW_LIVE=1. Webhooks are signature-verified and processed
once per event id.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from . import core
from .db import now

ACTIVE = ("active", "trialing")


class BillingError(Exception):
    pass


class SignatureError(BillingError):
    pass


# ---------------------------------------------------------------- entitlements

def org_is_paid(org) -> bool:
    return org["subscription_status"] in ACTIVE or (
        org["subscription_status"] == "past_due" and (org["current_period_end"] or 0) > now())


def make_limit_checker(cfg):
    """Returns a callable for core.create_project / invites, or None when billing is off."""
    if not cfg.billing_enabled:
        return None

    def check(db, org_id: int, kind: str) -> None:
        org = db.execute("SELECT * FROM orgs WHERE id=?", (org_id,)).fetchone()
        if org_is_paid(org):
            return
        if kind == "projects":
            n = db.execute("SELECT count(*) FROM projects WHERE org_id=?", (org_id,)).fetchone()[0]
            if n >= cfg.free_max_projects:
                raise core.LimitReached(f"The free plan includes {cfg.free_max_projects} project(s). Subscribe to add more.")
        elif kind == "members":
            n = db.execute("SELECT count(*) FROM memberships WHERE org_id=?", (org_id,)).fetchone()[0]
            n += db.execute("SELECT count(*) FROM invites WHERE org_id=? AND used_at IS NULL AND expires_at>?", (org_id, now())).fetchone()[0]
            if n >= cfg.free_max_members:
                raise core.LimitReached(f"The free plan includes {cfg.free_max_members} member(s). Subscribe to add more.")
    return check


# ---------------------------------------------------------------- Stripe

class Stripe:
    def __init__(self, cfg):
        self.cfg = cfg
        if cfg.stripe_secret_key.startswith(("sk_live_", "rk_live_")) and not cfg.billing_allow_live:
            raise BillingError("Live Stripe keys are refused unless DL_BILLING_ALLOW_LIVE=1.")

    @property
    def test_mode(self) -> bool:
        return self.cfg.stripe_secret_key.startswith(("sk_test_", "rk_test_"))

    def _request(self, method: str, path: str, params: dict | None = None, idempotency_key: str | None = None) -> dict:
        data = urllib.parse.urlencode(params or {}).encode() if method != "GET" else None
        headers = {"Authorization": f"Bearer {self.cfg.stripe_secret_key}", "Stripe-Version": "2024-06-20"}
        if data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        req = urllib.request.Request(self.cfg.stripe_api_base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:  # noqa: S310 - fixed provider URL from config
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read()).get("error", {}).get("message", "")
            except ValueError:
                msg = ""
            raise BillingError(f"Stripe returned {e.code}: {msg or 'error'}") from None
        except urllib.error.URLError as e:
            raise BillingError(f"Could not reach Stripe: {e.reason}") from None

    def create_checkout(self, org, user_email: str | None, base_url: str, interval: str = "month") -> str:
        if interval == "year":
            if not self.cfg.stripe_price_id_yearly:
                raise BillingError("Yearly billing is not available on this server.")
            price = self.cfg.stripe_price_id_yearly
        elif interval == "month":
            price = self.cfg.stripe_price_id
        else:
            raise BillingError("Unknown billing interval.")
        params = {
            "mode": "subscription",
            "line_items[0][price]": price,
            "line_items[0][quantity]": "1",
            "client_reference_id": str(org["id"]),
            "metadata[org_id]": str(org["id"]),
            "subscription_data[metadata][org_id]": str(org["id"]),
            "success_url": f"{base_url}/org/billing?checkout=success",
            "cancel_url": f"{base_url}/org/billing?checkout=cancelled",
        }
        if org["billing_customer_id"]:
            params["customer"] = org["billing_customer_id"]
        elif user_email:
            params["customer_email"] = user_email
        # One checkout per org per 10 minutes is idempotent at Stripe.
        key = f"checkout-{org['id']}-{interval}-{int(time.time() // 600)}"
        session = self._request("POST", "/v1/checkout/sessions", params, idempotency_key=key)
        return session["url"]

    def cancel(self, org) -> dict:
        if not org["subscription_id"]:
            raise BillingError("This organization has no subscription to cancel.")
        return self._request("POST", f"/v1/subscriptions/{urllib.parse.quote(org['subscription_id'])}",
                             {"cancel_at_period_end": "true"}, idempotency_key=f"cancel-{org['subscription_id']}")

    def resume(self, org) -> dict:
        if not org["subscription_id"]:
            raise BillingError("No subscription.")
        return self._request("POST", f"/v1/subscriptions/{urllib.parse.quote(org['subscription_id'])}",
                             {"cancel_at_period_end": "false"})


def provider(cfg):
    if not cfg.billing_enabled:
        return None
    if cfg.billing_provider == "stripe":
        return Stripe(cfg)
    raise BillingError(f"Unknown billing provider {cfg.billing_provider}")


def verify_stripe_signature(payload: bytes, header: str, secret: str, tolerance: int = 300, at: int | None = None) -> None:
    if not secret:
        raise SignatureError("Webhook secret is not configured.")
    parts: dict[str, list[str]] = {}
    for item in (header or "").split(","):
        k, _, v = item.strip().partition("=")
        parts.setdefault(k, []).append(v)
    try:
        ts = int(parts["t"][0])
    except (KeyError, ValueError, IndexError):
        raise SignatureError("Missing timestamp in signature header.") from None
    if abs((at or int(time.time())) - ts) > tolerance:
        raise SignatureError("Signature timestamp outside the allowed window.")
    expected = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, s) for s in parts.get("v1", [])):
        raise SignatureError("Signature does not match.")


def sign_stripe_payload(payload: bytes, secret: str, ts: int | None = None) -> str:
    """Builds a Stripe-Signature header; used by tests and the local webhook simulator."""
    ts = ts or int(time.time())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


def handle_stripe_webhook(db, cfg, payload: bytes, sig_header: str) -> tuple[int, str]:
    """Verify, deduplicate and apply a webhook. Returns (http_status, message)."""
    try:
        verify_stripe_signature(payload, sig_header, cfg.stripe_webhook_secret)
    except SignatureError as e:
        return 400, str(e)
    try:
        event = json.loads(payload)
        event_id, etype, obj = event["id"], event["type"], event["data"]["object"]
    except (ValueError, KeyError, TypeError):
        return 400, "Malformed event."
    if event.get("livemode") and not cfg.billing_allow_live:
        return 400, "Live-mode event refused: live billing is not enabled on this server."
    with core.tx(db):
        try:
            db.execute("INSERT INTO billing_events(event_id,provider,type,received_at) VALUES (?,?,?,?)",
                       (event_id, "stripe", etype, now()))
        except Exception:  # sqlite3.IntegrityError: already processed
            return 200, "Duplicate event ignored."
        org_id, outcome = _apply_event(db, etype, obj)
        db.execute("UPDATE billing_events SET org_id=?, outcome=? WHERE event_id=?", (org_id, outcome, event_id))
        if org_id:
            core.audit(db, None, "billing." + etype, "org", org_id, org_id=org_id, outcome=outcome)
    return 200, outcome


def _org_for(db, obj) -> int | None:
    meta = obj.get("metadata") or {}
    customer = obj.get("customer")
    cand = meta.get("org_id") or obj.get("client_reference_id")
    if cand and str(cand).isdigit():
        org = db.execute("SELECT id, billing_customer_id FROM orgs WHERE id=?", (int(cand),)).fetchone()
        # A customer already bound to an org must match; an event can't move billing to another tenant.
        if org and (not org["billing_customer_id"] or not customer or org["billing_customer_id"] == customer):
            return org["id"]
        return None
    if customer:
        org = db.execute("SELECT id FROM orgs WHERE billing_customer_id=?", (customer,)).fetchone()
        return org["id"] if org else None
    return None


def _apply_event(db, etype: str, obj: dict) -> tuple[int | None, str]:
    org_id = _org_for(db, obj)
    if org_id is None:
        return None, "No matching organization; ignored."
    if etype == "checkout.session.completed":
        if obj.get("mode") != "subscription":
            return org_id, "Not a subscription checkout; ignored."
        db.execute("""UPDATE orgs SET billing_customer_id=COALESCE(billing_customer_id, ?), subscription_id=?,
                      subscription_status='active', plan='team', cancel_at_period_end=0 WHERE id=?""",
                   (obj.get("customer"), obj.get("subscription"), org_id))
        return org_id, "Subscription activated."
    if etype in ("customer.subscription.created", "customer.subscription.updated", "customer.subscription.deleted"):
        org = db.execute("SELECT subscription_id FROM orgs WHERE id=?", (org_id,)).fetchone()
        if org["subscription_id"] and obj.get("id") and org["subscription_id"] != obj.get("id") and etype != "customer.subscription.created":
            return org_id, "Event for a different subscription; ignored."
        status = "canceled" if etype.endswith("deleted") else obj.get("status", "")
        period_end = obj.get("current_period_end") or ((obj.get("items") or {}).get("data") or [{}])[0].get("current_period_end")
        db.execute("""UPDATE orgs SET subscription_id=COALESCE(?, subscription_id), subscription_status=?, current_period_end=?,
                      cancel_at_period_end=?, plan=?, billing_customer_id=COALESCE(billing_customer_id, ?) WHERE id=?""",
                   (obj.get("id"), status, period_end, int(bool(obj.get("cancel_at_period_end"))),
                    "team" if status in ACTIVE else "free", obj.get("customer"), org_id))
        return org_id, f"Subscription status {status}."
    if etype == "invoice.payment_failed":
        db.execute("UPDATE orgs SET subscription_status='past_due' WHERE id=?", (org_id,))
        return org_id, "Payment failed; marked past due."
    return org_id, "Event type not used; recorded."
