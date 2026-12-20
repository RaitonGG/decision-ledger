"""Configuration from environment variables. No secrets have defaults."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

EDITIONS = ("local", "selfhost", "hosted")


def default_db_path() -> str:
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(Path.home(), ".local", "share")
    new, old = os.path.join(base, "hard-decision"), os.path.join(base, "decision-ledger")
    # Ledgers made before the project was renamed stay where they are.
    if os.path.exists(os.path.join(old, "ledger.sqlite3")) and not os.path.exists(os.path.join(new, "ledger.sqlite3")):
        return os.path.join(old, "ledger.sqlite3")
    return os.path.join(new, "ledger.sqlite3")


def _bool(name: str, default: bool = False) -> bool:
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int | None) -> int | None:
    v = os.environ.get(name)
    return int(v) if v not in (None, "") else default


@dataclass
class Config:
    edition: str = "local"
    db_path: str = field(default_factory=default_db_path)
    base_url: str = ""
    secure_cookies: bool = False
    allow_signup: bool = False
    setup_token: str = ""
    session_days: int = 14
    max_upload_mb: int = 20
    # AI processing is off unless the operator enables it AND an org owner consents AND a project enables it.
    ai_available: bool = False
    ai_model: str = "claude-opus-5-5"
    # Billing: only the hosted edition can enable it.
    billing_provider: str = "none"
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    stripe_price_id: str = ""
    # Optional second price for yearly billing. When set, admins can choose monthly or yearly.
    stripe_price_id_yearly: str = ""
    stripe_api_base: str = "https://api.stripe.com"
    billing_allow_live: bool = False
    free_max_projects: int = 1
    free_max_members: int = 3
    # Self-hosting page: optional affiliate link (unset by default).
    hostinger_affiliate_url: str = ""
    affiliate_disclosure: str = ""
    backup_dir: str = ""
    backup_interval_hours: int | None = None
    backup_keep: int = 14
    trust_proxy: bool = False
    # AGPL-3.0 section 13: users of a network service must be offered the source.
    # If you run a modified version, point this at your modified source.
    source_url: str = "https://github.com/RaitonGG/hard-decision"

    @property
    def billing_enabled(self) -> bool:
        return self.edition == "hosted" and self.billing_provider != "none"

    @property
    def multi_user(self) -> bool:
        return self.edition in ("selfhost", "hosted")

    def validate(self) -> list[str]:
        problems = []
        if self.edition not in EDITIONS:
            problems.append(f"DL_EDITION must be one of {EDITIONS}")
        if self.billing_provider not in ("none", "stripe"):
            problems.append("DL_BILLING_PROVIDER must be 'none' or 'stripe'")
        if self.billing_provider != "none" and self.edition != "hosted":
            problems.append("Billing can only be enabled in the hosted edition; set DL_BILLING_PROVIDER=none")
        if self.billing_enabled and self.billing_provider == "stripe":
            for name, val in (("DL_STRIPE_SECRET_KEY", self.stripe_secret_key),
                              ("DL_STRIPE_WEBHOOK_SECRET", self.stripe_webhook_secret),
                              ("DL_STRIPE_PRICE_ID", self.stripe_price_id)):
                if not val:
                    problems.append(f"{name} is required when DL_BILLING_PROVIDER=stripe")
            if self.stripe_secret_key.startswith(("sk_live_", "rk_live_")) and not self.billing_allow_live:
                problems.append("A live Stripe key was supplied. Set DL_BILLING_ALLOW_LIVE=1 only after the owner approves real charges.")
        if self.edition != "local" and not self.secure_cookies and self.base_url.startswith("https://"):
            problems.append("DL_SECURE_COOKIES should be 1 when DL_BASE_URL is https")
        return problems


def load(**overrides) -> Config:
    e = os.environ.get
    cfg = Config(
        edition=e("DL_EDITION", "local"),
        db_path=e("DL_DB") or default_db_path(),
        base_url=(e("DL_BASE_URL") or "").rstrip("/"),
        secure_cookies=_bool("DL_SECURE_COOKIES"),
        allow_signup=_bool("DL_ALLOW_SIGNUP", default=e("DL_EDITION") == "hosted"),
        setup_token=e("DL_SETUP_TOKEN", ""),
        session_days=_int("DL_SESSION_DAYS", 14),
        max_upload_mb=_int("DL_MAX_UPLOAD_MB", 20),
        ai_available=_bool("DL_AI_ENABLED") and not _bool("DL_DISABLE_AI"),
        ai_model=e("DL_AI_MODEL", "claude-opus-5-5"),
        billing_provider=e("DL_BILLING_PROVIDER", "none"),
        stripe_secret_key=e("DL_STRIPE_SECRET_KEY", ""),
        stripe_webhook_secret=e("DL_STRIPE_WEBHOOK_SECRET", ""),
        stripe_price_id=e("DL_STRIPE_PRICE_ID", ""),
        stripe_price_id_yearly=e("DL_STRIPE_PRICE_ID_YEARLY", ""),
        stripe_api_base=e("DL_STRIPE_API_BASE", "https://api.stripe.com").rstrip("/"),
        billing_allow_live=_bool("DL_BILLING_ALLOW_LIVE"),
        free_max_projects=_int("DL_FREE_MAX_PROJECTS", 1),
        free_max_members=_int("DL_FREE_MAX_MEMBERS", 3),
        hostinger_affiliate_url=e("DL_HOSTINGER_AFFILIATE_URL", ""),
        affiliate_disclosure=e("DL_AFFILIATE_DISCLOSURE", ""),
        backup_dir=e("DL_BACKUP_DIR", ""),
        backup_interval_hours=_int("DL_BACKUP_INTERVAL_HOURS", None),
        backup_keep=_int("DL_BACKUP_KEEP", 14),
        trust_proxy=_bool("DL_TRUST_PROXY"),
        source_url=e("DL_SOURCE_URL", "https://github.com/RaitonGG/hard-decision"),
    )
    for k, v in overrides.items():
        setattr(cfg, k, v)
    if cfg.edition != "hosted":
        cfg.billing_provider = "none" if cfg.billing_provider == "none" else cfg.billing_provider
    return cfg
