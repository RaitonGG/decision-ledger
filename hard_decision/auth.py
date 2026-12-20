"""Passwords, browser sessions, invites and login throttling."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import threading
import time

from . import core
from .db import now

_N, _R, _P = 2 ** 14, 8, 1


def hash_password(password: str) -> str:
    if len(password) < 10:
        raise core.Invalid("Use a password of at least 10 characters.")
    if len(password) > 1024:
        raise core.Invalid("Password is too long.")
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return f"scrypt${_N}${_R}${_P}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def check_password(password: str, stored: str | None) -> bool:
    if not stored or not stored.startswith("scrypt$"):
        # Constant-ish work even for unknown users.
        hashlib.scrypt(b"x", salt=b"0" * 16, n=_N, r=_R, p=_P, dklen=32)
        return False
    _, n, r, p, salt, dk = stored.split("$")
    test = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=32)
    return hmac.compare_digest(test, base64.b64decode(dk))


def create_session(db, user_id: int, days: int) -> tuple[str, str]:
    raw = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(24)
    db.execute("INSERT INTO sessions(token_hash,user_id,csrf,created_at,expires_at) VALUES (?,?,?,?,?)",
               (hashlib.sha256(raw.encode()).hexdigest(), user_id, csrf, now(), now() + days * 86400))
    db.execute("DELETE FROM sessions WHERE expires_at < ?", (now(),))
    return raw, csrf


def session_user(db, raw: str | None):
    if not raw:
        return None
    row = db.execute("""SELECT s.csrf, s.token_hash, u.* FROM sessions s JOIN users u ON u.id=s.user_id
                        WHERE s.token_hash=? AND s.expires_at>? AND u.disabled=0""",
                     (hashlib.sha256(raw.encode()).hexdigest(), now())).fetchone()
    return row


def end_session(db, raw: str | None) -> None:
    if raw:
        db.execute("DELETE FROM sessions WHERE token_hash=?", (hashlib.sha256(raw.encode()).hexdigest(),))


def end_all_sessions(db, user_id: int) -> None:
    db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))


def authenticate(db, email: str, password: str):
    row = db.execute("SELECT * FROM users WHERE email=? AND disabled=0", ((email or "").strip().lower(),)).fetchone()
    ok = check_password(password or "", row["password_hash"] if row else None)
    return row if (row and ok) else None


def change_password(db, user_id: int, current: str, new: str) -> None:
    row = db.execute("SELECT password_hash FROM users WHERE id=?", (user_id,)).fetchone()
    if row["password_hash"] and not check_password(current, row["password_hash"]):
        raise core.Forbidden("Current password is incorrect.")
    db.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(new), user_id))
    end_all_sessions(db, user_id)


# ---------------------------------------------------------------- invites (links are shown to the inviter; no email is sent)

def create_invite(db, actor: core.Actor, role: str, email: str | None = None, check_limit=None) -> str:
    if not actor.is_org_admin:
        raise core.Forbidden("Only owners and admins can invite people.")
    if role not in ("admin", "member") or (role == "admin" and actor.org_role != "owner"):
        raise core.Forbidden("Only owners can invite admins.")
    if check_limit:
        check_limit(db, actor.org_id, "members")
    raw, h = core.new_token("dli")
    with core.tx(db):
        iid = db.execute("INSERT INTO invites(org_id,token_hash,email,role,created_by,created_at,expires_at) VALUES (?,?,?,?,?,?,?)",
                         (actor.org_id, h, (email or "").strip().lower() or None, role, actor.user_id, now(), now() + 7 * 86400)).lastrowid
        core.audit(db, actor, "invite.create", "invite", iid, role=role)
    return raw


def get_invite(db, raw: str):
    h = hashlib.sha256((raw or "").encode()).hexdigest()
    inv = db.execute("""SELECT i.*, o.name org_name FROM invites i JOIN orgs o ON o.id=i.org_id
                        WHERE token_hash=? AND used_at IS NULL AND expires_at>?""", (h, now())).fetchone()
    if not inv:
        raise core.NotFound("This invitation is invalid, used, or expired.")
    return inv


def accept_invite(db, raw: str, user_id: int) -> int:
    inv = get_invite(db, raw)
    user = db.execute("SELECT email FROM users WHERE id=?", (user_id,)).fetchone()
    if inv["email"] and inv["email"] != user["email"].lower():
        raise core.Forbidden("This invitation was issued for a different email address.")
    with core.tx(db):
        db.execute("UPDATE invites SET used_at=? WHERE id=?", (now(), inv["id"]))
        db.execute("INSERT OR IGNORE INTO memberships(org_id,user_id,role) VALUES (?,?,?)", (inv["org_id"], user_id, inv["role"]))
        core.audit(db, core.Actor(user_id, inv["org_id"], inv["role"]), "invite.accept", "invite", inv["id"])
    return inv["org_id"]


def set_org_role(db, actor: core.Actor, user_id: int, role: str | None) -> None:
    if not actor.is_org_admin:
        raise core.Forbidden("Only owners and admins can change membership.")
    target = db.execute("SELECT role FROM memberships WHERE org_id=? AND user_id=?", (actor.org_id, user_id)).fetchone()
    if not target:
        raise core.NotFound("Member not found.")
    if (target["role"] == "owner" or role == "owner") and actor.org_role != "owner":
        raise core.Forbidden("Only owners can change owners.")
    owners = db.execute("SELECT count(*) FROM memberships WHERE org_id=? AND role='owner'", (actor.org_id,)).fetchone()[0]
    if target["role"] == "owner" and role != "owner" and owners <= 1:
        raise core.Invalid("An organization needs at least one owner.")
    with core.tx(db):
        if role is None:
            db.execute("DELETE FROM memberships WHERE org_id=? AND user_id=?", (actor.org_id, user_id))
            db.execute("DELETE FROM project_members WHERE user_id=? AND project_id IN (SELECT id FROM projects WHERE org_id=?)",
                       (user_id, actor.org_id))
            db.execute("UPDATE api_tokens SET revoked_at=? WHERE user_id=? AND org_id=? AND revoked_at IS NULL",
                       (now(), user_id, actor.org_id))
        else:
            if role not in core.ORG_ROLES:
                raise core.Invalid("Unknown role.")
            db.execute("UPDATE memberships SET role=? WHERE org_id=? AND user_id=?", (role, actor.org_id, user_id))
        core.audit(db, actor, "org.member", "user", user_id, role=role)


def delete_account(db, user_id: int) -> None:
    sole = db.execute("""SELECT o.name FROM orgs o JOIN memberships m ON m.org_id=o.id AND m.user_id=? AND m.role='owner'
                         WHERE (SELECT count(*) FROM memberships x WHERE x.org_id=o.id AND x.role='owner')=1
                           AND (SELECT count(*) FROM memberships y WHERE y.org_id=o.id) > 1""", (user_id,)).fetchall()
    if sole:
        raise core.Invalid("Transfer ownership or delete these organizations first: " + ", ".join(r["name"] for r in sole))
    with core.tx(db):
        # Orgs where this user is the only member are deleted with the account.
        for r in db.execute("""SELECT org_id FROM memberships m WHERE user_id=?
                               AND (SELECT count(*) FROM memberships x WHERE x.org_id=m.org_id)=1""", (user_id,)).fetchall():
            db.execute("DELETE FROM orgs WHERE id=?", (r["org_id"],))
        db.execute("UPDATE decisions SET created_by=NULL WHERE created_by=?", (user_id,))
        db.execute("DELETE FROM users WHERE id=?", (user_id,))
        core.audit(db, None, "account.delete", "user", user_id)


# ---------------------------------------------------------------- throttling

class Throttle:
    """In-memory sliding window per key (IP and email). Resets on restart."""

    def __init__(self, limit: int = 8, window: int = 600):
        self.limit, self.window = limit, window
        self.hits: dict[str, list[float]] = {}
        self.lock = threading.Lock()

    def blocked(self, *keys: str) -> bool:
        t = time.time()
        with self.lock:
            for k in keys:
                hits = [h for h in self.hits.get(k, []) if t - h < self.window]
                self.hits[k] = hits
                if len(hits) >= self.limit:
                    return True
        return False

    def hit(self, *keys: str) -> None:
        with self.lock:
            for k in keys:
                self.hits.setdefault(k, []).append(time.time())

    def reset(self, *keys: str) -> None:
        with self.lock:
            for k in keys:
                self.hits.pop(k, None)
