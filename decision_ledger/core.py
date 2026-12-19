"""Ledger rules: tenants, permissions, review workflow, sources, and agent context.

Every read and write goes through an Actor scoped to one organization. Rows from other
organizations are reported as not found, so ids cannot be probed across tenants.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from .db import now

STATUSES = ("suggested", "pending", "approved", "rejected")
ORG_ROLES = ("owner", "admin", "member")
PROJECT_ROLES = ("viewer", "contributor", "reviewer", "maintainer")
PERMS = {
    "viewer": {"read"},
    "contributor": {"read", "create", "edit", "import"},
    "reviewer": {"read", "create", "edit", "import", "review", "archive"},
    "maintainer": {"read", "create", "edit", "import", "review", "archive", "delete", "manage"},
}
CONTEXT_CHAR_LIMIT = 9500  # Claude Code caps hook context at 10,000 characters.


class LedgerError(Exception):
    status = 400


class NotFound(LedgerError):
    status = 404


class Forbidden(LedgerError):
    status = 403


class Invalid(LedgerError):
    status = 400


class LimitReached(LedgerError):
    status = 402


@dataclass(frozen=True)
class Actor:
    user_id: int
    org_id: int
    org_role: str
    name: str = ""

    @property
    def is_org_admin(self) -> bool:
        return self.org_role in ("owner", "admin")


def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return (s or "project")[:60]


def audit(db, actor: Actor | None, action: str, target_type: str | None = None, target_id: int | None = None, **detail):
    db.execute("INSERT INTO audit_log(org_id,actor_id,action,target_type,target_id,detail,at) VALUES (?,?,?,?,?,?,?)",
               (actor.org_id if actor else detail.pop("org_id", None), actor.user_id if actor else None, action,
                target_type, target_id, json.dumps(detail, sort_keys=True) if detail else "", now()))


class tx:
    """BEGIN IMMEDIATE ... COMMIT/ROLLBACK for autocommit connections; nests safely."""

    def __init__(self, db: sqlite3.Connection):
        self.db = db
        self.outer = False

    def __enter__(self):
        if not self.db.in_transaction:
            self.db.execute("BEGIN IMMEDIATE")
            self.outer = True
        return self.db

    def __exit__(self, et, ev, tb):
        if self.outer:
            self.db.execute("ROLLBACK" if et else "COMMIT")
        return False


# ---------------------------------------------------------------- orgs and users

def create_user(db, email: str, name: str, password_hash: str | None, *, site_admin: bool = False) -> int:
    email = email.strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+", email):
        raise Invalid("Enter a valid email address.")
    if db.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
        raise Invalid("An account with that email already exists.")
    return db.execute("INSERT INTO users(email,name,password_hash,is_site_admin,created_at) VALUES (?,?,?,?,?)",
                      (email, name.strip() or email.split("@")[0], password_hash, int(site_admin), now())).lastrowid


def create_org(db, name: str, owner_id: int) -> int:
    name = name.strip()
    if not name:
        raise Invalid("Organization name is required.")
    base = slugify(name)
    slug, n = base, 2
    while db.execute("SELECT 1 FROM orgs WHERE slug=?", (slug,)).fetchone():
        slug, n = f"{base}-{n}", n + 1
    with tx(db):
        org_id = db.execute("INSERT INTO orgs(name,slug,created_at) VALUES (?,?,?)", (name, slug, now())).lastrowid
        db.execute("INSERT INTO memberships(org_id,user_id,role) VALUES (?,?,'owner')", (org_id, owner_id))
        audit(db, Actor(owner_id, org_id, "owner"), "org.create", "org", org_id)
    return org_id


def actor_for(db, user_id: int, org_id: int) -> Actor:
    row = db.execute("""SELECT m.role, u.name, u.disabled FROM memberships m JOIN users u ON u.id=m.user_id
                        WHERE m.user_id=? AND m.org_id=?""", (user_id, org_id)).fetchone()
    if not row or row["disabled"]:
        raise Forbidden("You are not a member of this organization.")
    return Actor(user_id, org_id, row["role"], row["name"])


def user_orgs(db, user_id: int) -> list[sqlite3.Row]:
    return db.execute("""SELECT o.*, m.role FROM orgs o JOIN memberships m ON m.org_id=o.id
                         WHERE m.user_id=? ORDER BY o.name""", (user_id,)).fetchall()


def adopt_local_org(db, owner_id: int, name: str) -> int | None:
    """When a server is set up on a ledger that was used by the local edition or migrated from v1,
    hand its existing "Local" organization (and every project and decision in it) to the first
    administrator instead of leaving it unreachable. Returns the org id, or None if there is none."""
    row = db.execute("SELECT id FROM orgs WHERE slug='local'").fetchone()
    if not row:
        return None
    org_id = row["id"]
    real = db.execute("""SELECT 1 FROM memberships m JOIN users u ON u.id=m.user_id
                         WHERE m.org_id=? AND u.password_hash IS NOT NULL""", (org_id,)).fetchone()
    if real:
        return None
    with tx(db):
        db.execute("DELETE FROM memberships WHERE org_id=?", (org_id,))
        db.execute("INSERT INTO memberships(org_id,user_id,role) VALUES (?,?,'owner')", (org_id, owner_id))
        if name.strip():
            db.execute("UPDATE orgs SET name=? WHERE id=?", (name.strip(), org_id))
        audit(db, Actor(owner_id, org_id, "owner"), "org.adopt_local", "org", org_id)
    return org_id


def ensure_local(db) -> Actor:
    """Local edition: one organization and one user, created on first use."""
    row = db.execute("SELECT id FROM orgs WHERE slug='local'").fetchone()
    if row:
        org_id = row["id"]
        uid = db.execute("SELECT user_id FROM memberships WHERE org_id=? AND role='owner' ORDER BY user_id LIMIT 1",
                         (org_id,)).fetchone()["user_id"]
        return actor_for(db, uid, org_id)
    with tx(db):
        uid = db.execute("INSERT INTO users(email,name,created_at) VALUES ('local@localhost','Local user',?)", (now(),)).lastrowid
        org_id = db.execute("INSERT INTO orgs(name,slug,created_at) VALUES ('Local','local',?)", (now(),)).lastrowid
        db.execute("INSERT INTO memberships(org_id,user_id,role) VALUES (?,?,'owner')", (org_id, uid))
    return Actor(uid, org_id, "owner", "Local user")


# ---------------------------------------------------------------- projects and permissions

def project_role(db, actor: Actor, project) -> str | None:
    if project["org_id"] != actor.org_id:
        return None
    if actor.is_org_admin:
        return "maintainer"
    row = db.execute("SELECT role FROM project_members WHERE project_id=? AND user_id=?",
                     (project["id"], actor.user_id)).fetchone()
    return row["role"] if row else None


def can(db, actor: Actor, project, perm: str) -> bool:
    role = project_role(db, actor, project)
    return bool(role) and perm in PERMS[role]


def require(db, actor: Actor, project, perm: str) -> None:
    role = project_role(db, actor, project)
    if role is None:
        raise NotFound("Project not found.")
    if perm not in PERMS[role]:
        raise Forbidden(f"Your role ({role}) does not allow this action.")


def get_project(db, actor: Actor, slug_or_id) -> sqlite3.Row:
    col = "id" if isinstance(slug_or_id, int) else "slug"
    p = db.execute(f"SELECT * FROM projects WHERE org_id=? AND {col}=?", (actor.org_id, slug_or_id)).fetchone()
    if not p or project_role(db, actor, p) is None:
        raise NotFound("Project not found.")
    return p


def list_projects(db, actor: Actor, include_archived: bool = False) -> list[dict]:
    rows = db.execute("""SELECT p.*,
          (SELECT count(*) FROM decisions d WHERE d.project_id=p.id AND d.status='approved' AND d.archived_at IS NULL) approved,
          (SELECT count(*) FROM decisions d WHERE d.project_id=p.id AND d.status IN ('pending','suggested') AND d.archived_at IS NULL) to_review
        FROM projects p WHERE p.org_id=? ORDER BY p.archived_at IS NOT NULL, p.name""", (actor.org_id,)).fetchall()
    out = []
    for r in rows:
        role = project_role(db, actor, r)
        if role and (include_archived or not r["archived_at"]):
            d = dict(r)
            d["role"] = role
            out.append(d)
    return out


def create_project(db, actor: Actor, name: str, description: str = "", *, slug: str | None = None, check_limit=None) -> sqlite3.Row:
    if not actor.is_org_admin:
        raise Forbidden("Only organization owners and admins can create projects.")
    name = name.strip()
    if not name:
        raise Invalid("Project name is required.")
    if check_limit:
        check_limit(db, actor.org_id, "projects")
    base = slugify(slug or name)
    s, n = base, 2
    while db.execute("SELECT 1 FROM projects WHERE org_id=? AND slug=?", (actor.org_id, s)).fetchone():
        s, n = f"{base}-{n}", n + 1
    with tx(db):
        pid = db.execute("INSERT INTO projects(org_id,name,slug,description,created_at) VALUES (?,?,?,?,?)",
                         (actor.org_id, name, s, description.strip(), now())).lastrowid
        audit(db, actor, "project.create", "project", pid)
    return db.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()


def update_project_settings(db, actor: Actor, project, **fields) -> None:
    require(db, actor, project, "manage")
    allowed = {"name", "description", "ai_enabled", "auto_capture", "require_distinct_reviewer", "retention_days"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if "ai_enabled" in sets and sets["ai_enabled"]:
        org = db.execute("SELECT ai_consent_at FROM orgs WHERE id=?", (actor.org_id,)).fetchone()
        if not org["ai_consent_at"]:
            raise Forbidden("An organization owner must record consent to external AI processing first.")
    if "retention_days" in sets and sets["retention_days"] is not None:
        if int(sets["retention_days"]) < 1:
            raise Invalid("Retention must be at least 1 day, or blank to keep suggestions until reviewed.")
    if not sets:
        return
    with tx(db):
        db.execute(f"UPDATE projects SET {', '.join(k + '=?' for k in sets)} WHERE id=?", (*sets.values(), project["id"]))
        audit(db, actor, "project.settings", "project", project["id"], fields=sorted(sets))


def set_project_archived(db, actor: Actor, project, archived: bool) -> None:
    require(db, actor, project, "manage")
    with tx(db):
        db.execute("UPDATE projects SET archived_at=? WHERE id=?", (now() if archived else None, project["id"]))
        audit(db, actor, "project.archive" if archived else "project.unarchive", "project", project["id"])


def delete_project(db, actor: Actor, project) -> None:
    require(db, actor, project, "manage")
    if not actor.is_org_admin:
        raise Forbidden("Only organization owners and admins can delete projects.")
    with tx(db):
        db.execute("DELETE FROM projects WHERE id=? AND org_id=?", (project["id"], actor.org_id))
        audit(db, actor, "project.delete", "project", project["id"])


def set_project_member(db, actor: Actor, project, user_id: int, role: str | None) -> None:
    require(db, actor, project, "manage")
    if role is not None and role not in PROJECT_ROLES:
        raise Invalid("Unknown project role.")
    if not db.execute("SELECT 1 FROM memberships WHERE org_id=? AND user_id=?", (actor.org_id, user_id)).fetchone():
        raise NotFound("That person is not a member of this organization.")
    with tx(db):
        if role is None:
            db.execute("DELETE FROM project_members WHERE project_id=? AND user_id=?", (project["id"], user_id))
        else:
            db.execute("INSERT INTO project_members(project_id,user_id,role) VALUES (?,?,?) "
                       "ON CONFLICT(project_id,user_id) DO UPDATE SET role=excluded.role", (project["id"], user_id, role))
        audit(db, actor, "project.member", "project", project["id"], user=user_id, role=role)


def project_members(db, actor: Actor, project) -> list[sqlite3.Row]:
    require(db, actor, project, "read")
    return db.execute("""SELECT u.id, u.name, u.email, m.role org_role, pm.role project_role
        FROM memberships m JOIN users u ON u.id=m.user_id
        LEFT JOIN project_members pm ON pm.user_id=u.id AND pm.project_id=?
        WHERE m.org_id=? ORDER BY u.name""", (project["id"], actor.org_id)).fetchall()


# ---------------------------------------------------------------- decisions

def _decision(db, actor: Actor, decision_id: int) -> tuple[sqlite3.Row, sqlite3.Row]:
    d = db.execute("SELECT * FROM decisions WHERE id=? AND org_id=?", (decision_id, actor.org_id)).fetchone()
    if not d:
        raise NotFound("Decision not found.")
    p = db.execute("SELECT * FROM projects WHERE id=?", (d["project_id"],)).fetchone()
    if project_role(db, actor, p) is None:
        raise NotFound("Decision not found.")
    return d, p


def get_decision(db, actor: Actor, decision_id: int) -> dict:
    d, p = _decision(db, actor, decision_id)
    require(db, actor, p, "read")
    out = dict(d)
    out["project"] = dict(p)
    out["sources"] = [dict(s) | {"locator": json.loads(s["locator"] or "{}")} for s in
                      db.execute("SELECT * FROM decision_sources WHERE decision_id=? ORDER BY id", (d["id"],))]
    out["revisions"] = [dict(r) for r in db.execute(
        """SELECT r.*, u.name changed_by_name FROM decision_revisions r LEFT JOIN users u ON u.id=r.changed_by
           WHERE decision_id=? ORDER BY revision DESC, id DESC""", (d["id"],))]
    out["approved_by_name"] = _username(db, d["approved_by"])
    out["created_by_name"] = _username(db, d["created_by"])
    return out


def _username(db, uid):
    if not uid:
        return None
    r = db.execute("SELECT name FROM users WHERE id=?", (uid,)).fetchone()
    return r["name"] if r else "deleted user"


def _validate_text(text: str) -> str:
    text = (text or "").strip()
    if not text:
        raise Invalid("Decision text is required.")
    if len(text) > 4000:
        raise Invalid("Decision text is limited to 4,000 characters.")
    return text


def create_decision(db, actor: Actor, project, text: str, *, rationale: str = "", source: dict | None = None,
                    status: str = "pending", origin: str = "manual", note: str = "") -> int:
    require(db, actor, project, "create")
    if status not in ("pending", "suggested"):
        raise Invalid("New decisions start as pending or suggested; approval is a separate review step.")
    text = _validate_text(text)
    if not source or not (source.get("label") or "").strip():
        raise Invalid("A source reference is required (where the decision came from).")
    t = now()
    with tx(db):
        did = db.execute("""INSERT INTO decisions(org_id,project_id,text,rationale,status,origin,revision,last_edited_by,
                              created_by,created_at,updated_at) VALUES (?,?,?,?,?,?,1,?,?,?,?)""",
                         (actor.org_id, project["id"], text, rationale.strip(), status, origin, actor.user_id,
                          actor.user_id, t, t)).lastrowid
        add_source(db, actor, did, **source)
        db.execute("INSERT INTO decision_revisions(decision_id,org_id,revision,text,rationale,status,changed_by,changed_at,note) "
                   "VALUES (?,?,1,?,?,?,?,?,?)", (did, actor.org_id, text, rationale.strip(), status, actor.user_id, t,
                                                    note or ("Suggested by detection" if status == "suggested" else "Created")))
        audit(db, actor, "decision.create", "decision", did, status=status, origin=origin)
    return did


def add_source(db, actor: Actor, decision_id: int, *, label: str, kind: str = "manual", locator: dict | None = None,
               excerpt: str = "", content_sha256: str | None = None, verification: str | None = None,
               verification_note: str | None = None) -> int:
    label = label.strip()[:500]
    if kind == "manual" and verification is None:
        verification, verification_note = "unverifiable", "Entered by a person; Decision Ledger cannot check it."
    return db.execute("""INSERT INTO decision_sources(decision_id,org_id,kind,label,locator,excerpt,content_sha256,captured_at,
                           verification,verification_note) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                      (decision_id, actor.org_id, kind, label, json.dumps(locator or {}), excerpt[:2000], content_sha256,
                       now(), verification or "unverifiable", verification_note or "")).lastrowid


def edit_decision(db, actor: Actor, decision_id: int, *, text: str | None = None, rationale: str | None = None,
                  source: dict | None = None, note: str = "") -> None:
    """Any edit returns the decision to pending review. An approved decision stops being injected until re-approved."""
    d, p = _decision(db, actor, decision_id)
    require(db, actor, p, "edit")
    new_text = _validate_text(text if text is not None else d["text"])
    new_rationale = (rationale if rationale is not None else d["rationale"]).strip()
    if new_text == d["text"] and new_rationale == d["rationale"] and not source:
        return
    rev = d["revision"] + 1
    t = now()
    with tx(db):
        db.execute("""UPDATE decisions SET text=?, rationale=?, status='pending', revision=?, approved_revision=NULL,
                      approved_by=NULL, approved_at=NULL, last_edited_by=?, updated_at=? WHERE id=?""",
                   (new_text, new_rationale, rev, actor.user_id, t, d["id"]))
        if source and (source.get("label") or "").strip():
            add_source(db, actor, d["id"], **source)
        db.execute("INSERT INTO decision_revisions(decision_id,org_id,revision,text,rationale,status,changed_by,changed_at,note) "
                   "VALUES (?,?,?,?,?, 'pending', ?,?,?)",
                   (d["id"], actor.org_id, rev, new_text, new_rationale, actor.user_id, t,
                    note or ("Edited after approval; needs review again" if d["status"] == "approved" else "Edited")))
        audit(db, actor, "decision.edit", "decision", d["id"], was=d["status"], revision=rev)


def review_decision(db, actor: Actor, decision_id: int, approve: bool, note: str = "") -> None:
    d, p = _decision(db, actor, decision_id)
    require(db, actor, p, "review")
    if d["archived_at"]:
        raise Invalid("Unarchive the decision before reviewing it.")
    if approve and p["require_distinct_reviewer"] and d["last_edited_by"] == actor.user_id:
        raise Forbidden("This project requires a different person to approve the latest revision.")
    status = "approved" if approve else "rejected"
    t = now()
    with tx(db):
        db.execute("""UPDATE decisions SET status=?, approved_revision=?, approved_by=?, approved_at=?, updated_at=? WHERE id=?""",
                   (status, d["revision"] if approve else None, actor.user_id if approve else None,
                    t if approve else None, t, d["id"]))
        db.execute("INSERT INTO decision_revisions(decision_id,org_id,revision,text,rationale,status,changed_by,changed_at,note) "
                   "VALUES (?,?,?,?,?,?,?,?,?)", (d["id"], actor.org_id, d["revision"], d["text"], d["rationale"], status,
                                                  actor.user_id, t, note or ("Approved" if approve else "Rejected")))
        audit(db, actor, f"decision.{status}", "decision", d["id"], revision=d["revision"])


def set_archived(db, actor: Actor, decision_id: int, archived: bool) -> None:
    d, p = _decision(db, actor, decision_id)
    require(db, actor, p, "archive")
    with tx(db):
        db.execute("UPDATE decisions SET archived_at=?, updated_at=? WHERE id=?", (now() if archived else None, now(), d["id"]))
        audit(db, actor, "decision.archive" if archived else "decision.unarchive", "decision", d["id"])


def delete_decision(db, actor: Actor, decision_id: int) -> None:
    """Hard delete: text, sources and revision history are removed. The audit log keeps only the id."""
    d, p = _decision(db, actor, decision_id)
    require(db, actor, p, "delete")
    with tx(db):
        db.execute("DELETE FROM decisions WHERE id=?", (d["id"],))
        audit(db, actor, "decision.delete", "decision", d["id"])


def list_decisions(db, actor: Actor, project, *, status: str | None = None, q: str = "", archived: bool = False,
                   limit: int = 500) -> list[dict]:
    require(db, actor, project, "read")
    sql = ["SELECT d.*, (SELECT count(*) FROM decision_sources s WHERE s.decision_id=d.id) n_sources,",
           "(SELECT group_concat(verification) FROM decision_sources s WHERE s.decision_id=d.id) verifications,",
           "(SELECT excerpt FROM decision_sources s WHERE s.decision_id=d.id ORDER BY s.id LIMIT 1) first_excerpt,",
           "(SELECT name FROM users u WHERE u.id=d.created_by) created_by_name",
           "FROM decisions d WHERE d.project_id=? AND d.org_id=?"]
    args: list = [project["id"], actor.org_id]
    sql.append("AND d.archived_at IS NOT NULL" if archived else "AND d.archived_at IS NULL")
    if status:
        if status not in STATUSES:
            raise Invalid("Unknown status filter.")
        sql.append("AND d.status=?")
        args.append(status)
    if q.strip():
        like = "%" + q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        sql.append("""AND (d.text LIKE ? ESCAPE '\\' OR d.rationale LIKE ? ESCAPE '\\' OR EXISTS (SELECT 1 FROM decision_sources s
                      WHERE s.decision_id=d.id AND (s.label LIKE ? ESCAPE '\\' OR s.excerpt LIKE ? ESCAPE '\\')))""")
        args += [like] * 4
    sql.append("ORDER BY CASE d.status WHEN 'suggested' THEN 0 WHEN 'pending' THEN 1 WHEN 'approved' THEN 2 ELSE 3 END, d.updated_at DESC LIMIT ?")
    args.append(limit)
    return [dict(r) for r in db.execute(" ".join(sql), args)]


def counts(db, actor: Actor, project) -> dict:
    require(db, actor, project, "read")
    out = {s: 0 for s in STATUSES}
    out["archived"] = 0
    for r in db.execute("SELECT status, archived_at IS NOT NULL arch, count(*) n FROM decisions WHERE project_id=? GROUP BY 1,2",
                        (project["id"],)):
        if r["arch"]:
            out["archived"] += r["n"]
        else:
            out[r["status"]] += r["n"]
    return out


def history(db, actor: Actor, project, limit: int = 100) -> list[dict]:
    require(db, actor, project, "read")
    return [dict(r) for r in db.execute(
        """SELECT a.*, u.name actor_name FROM audit_log a LEFT JOIN users u ON u.id=a.actor_id
           WHERE a.org_id=? AND ((a.target_type='project' AND a.target_id=?) OR (a.target_type='decision' AND a.target_id IN
           (SELECT id FROM decisions WHERE project_id=?))) ORDER BY a.id DESC LIMIT ?""",
        (actor.org_id, project["id"], project["id"], limit))]


# ---------------------------------------------------------------- source verification

def verify_source(db, actor: Actor, source_id: int) -> dict:
    s = db.execute("SELECT * FROM decision_sources WHERE id=? AND org_id=?", (source_id, actor.org_id)).fetchone()
    if not s:
        raise NotFound("Source not found.")
    _decision(db, actor, s["decision_id"])
    status, note = check_source(s["kind"], json.loads(s["locator"] or "{}"), s["content_sha256"])
    db.execute("UPDATE decision_sources SET verification=?, verification_note=?, verified_at=? WHERE id=?",
               (status, note, now(), source_id))
    return {"verification": status, "note": note}


def check_source(kind: str, locator: dict, content_sha256: str | None) -> tuple[str, str]:
    """Re-read a transcript reference on this machine. Returns (status, explanation).

    verified     - the referenced line still holds the same message text
    changed      - the file exists but the message at that location differs
    unavailable  - the file is not readable here (moved, deleted, or on another machine)
    unverifiable - the reference was typed by a person or the original file was not kept
    """
    if kind in ("manual", "legacy", "sync"):
        return "unverifiable", "Entered by a person; it cannot be checked automatically."
    if locator.get("retained") is False or not locator.get("path"):
        return "unverifiable", "The original file was uploaded and not kept; only the excerpt captured at import remains."
    from .importers import message_at
    path = Path(locator["path"])
    try:
        text = message_at(kind, path, int(locator.get("line", 0)))
    except FileNotFoundError:
        return "unavailable", f"{path} is not available on this machine."
    except (OSError, ValueError) as e:
        return "unavailable", f"Could not read the source: {e.__class__.__name__}."
    if text is None:
        return "changed", "The referenced line no longer contains a conversation message."
    if content_sha256 and hashlib.sha256(text.encode()).hexdigest() == content_sha256:
        return "verified", "The referenced message is unchanged."
    return "changed", "The message at this location differs from the one captured at import."


# ---------------------------------------------------------------- agent context

def approved_for_context(db, project_id: int) -> list[sqlite3.Row]:
    """The single query that decides what reaches an agent: approved, current revision, not archived."""
    return db.execute("""SELECT d.*, u.name approved_by_name FROM decisions d
        JOIN projects p ON p.id=d.project_id LEFT JOIN users u ON u.id=d.approved_by
        WHERE d.project_id=? AND d.status='approved' AND d.archived_at IS NULL AND p.archived_at IS NULL
          AND d.approved_revision = d.revision
        ORDER BY d.approved_at, d.id""", (project_id,)).fetchall()


def context_payload(db, actor: Actor, project) -> dict:
    require(db, actor, project, "read")
    rows = approved_for_context(db, project["id"])
    items = []
    for r in rows:
        srcs = db.execute("SELECT kind,label,verification FROM decision_sources WHERE decision_id=? ORDER BY id", (r["id"],)).fetchall()
        items.append({"id": r["id"], "revision": r["revision"], "text": r["text"], "rationale": r["rationale"],
                      "approved_at": r["approved_at"], "approved_by": r["approved_by_name"],
                      "sources": [dict(s) for s in srcs]})
    return {"project": {"name": project["name"], "slug": project["slug"]}, "generated_at": now(), "decisions": items}


def render_context(payload: dict, *, limit: int = CONTEXT_CHAR_LIMIT, footer_cmd: str | None = None) -> str:
    """Factual plain text for SessionStart hooks and exports, kept under the hook size cap."""
    import datetime as _dt
    proj = payload["project"]
    items = payload["decisions"]
    stamp = _dt.datetime.fromtimestamp(payload["generated_at"], _dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    if not items:
        return (f"Decision Ledger: project \"{proj['name']}\" has no approved decisions yet ({stamp}). "
                "Suggested and pending decisions are not included until a person approves them.")
    head = (f"Decision Ledger: {len(items)} approved decision(s) for project \"{proj['name']}\", exported {stamp}.\n"
            "Each entry was reviewed and approved by a person on this project. Sources show where it came from; "
            "\"unverified\" means the reference could not be checked automatically.\n")
    lines, used, shown = [head], len(head), 0
    for i, d in enumerate(items, 1):
        src = "; ".join(f"{s['label']} [{_verif_word(s['verification'])}]" for s in d["sources"]) or "none recorded"
        when = _dt.datetime.fromtimestamp(d["approved_at"] or payload["generated_at"], _dt.timezone.utc).strftime("%Y-%m-%d")
        entry = f"\n{i}. {_clean(d['text'])}\n"
        if d.get("rationale"):
            entry += f"   Rationale: {_clean(d['rationale'])}\n"
        entry += f"   Source: {_clean(src)} | decision #{d['id']} rev {d['revision']}, approved {when}" + \
                 (f" by {d['approved_by']}" if d.get("approved_by") else "") + "\n"
        tail_reserve = 260
        if used + len(entry) > limit - tail_reserve:
            break
        lines.append(entry)
        used += len(entry)
        shown += 1
    if shown < len(items):
        more = f"\n{len(items) - shown} more approved decision(s) were left out to stay within the agent's context size limit."
        if footer_cmd:
            more += f" Full list: run `{footer_cmd}`."
        lines.append(more + "\n")
    return "".join(lines)


def _verif_word(v: str) -> str:
    return {"verified": "verified", "changed": "source changed since capture", "unavailable": "source not available here"}.get(v, "unverified")


def _clean(s: str) -> str:
    # Keep the context plain text; neutralise tags the agent host treats specially.
    return re.sub(r"<\s*/?\s*system-reminder[^>]*>", "", s).replace("\r", "")


# ---------------------------------------------------------------- tokens

def new_token(prefix: str) -> tuple[str, str]:
    raw = f"{prefix}_{secrets.token_urlsafe(32)}"
    return raw, hashlib.sha256(raw.encode()).hexdigest()


def create_api_token(db, actor: Actor, name: str, scope: str, project=None) -> str:
    if scope not in ("read", "write"):
        raise Invalid("Scope must be read or write.")
    if project is not None:
        require(db, actor, project, "create" if scope == "write" else "read")
    elif not actor.is_org_admin:
        raise Forbidden("Only owners and admins can create organization-wide tokens.")
    raw, h = new_token("dlt")
    with tx(db):
        tid = db.execute("INSERT INTO api_tokens(org_id,user_id,project_id,name,scope,token_hash,created_at) VALUES (?,?,?,?,?,?,?)",
                         (actor.org_id, actor.user_id, project["id"] if project is not None else None, name.strip() or "token",
                          scope, h, now())).lastrowid
        audit(db, actor, "token.create", "token", tid, scope=scope)
    return raw


def actor_from_token(db, raw: str) -> tuple[Actor, sqlite3.Row]:
    h = hashlib.sha256(raw.encode()).hexdigest()
    t = db.execute("SELECT * FROM api_tokens WHERE token_hash=? AND revoked_at IS NULL", (h,)).fetchone()
    if not t:
        raise Forbidden("Invalid or revoked token.")
    actor = actor_for(db, t["user_id"], t["org_id"])  # token holder must still be a member
    db.execute("UPDATE api_tokens SET last_used_at=? WHERE id=?", (now(), t["id"]))
    return actor, t


def project_connections(db, actor: Actor, project) -> list[dict]:
    """Computers connected to a project on a team server: one per live token, newest activity first."""
    require(db, actor, project, "read")
    rows = db.execute("""SELECT t.id, t.name, t.scope, t.created_at, t.last_used_at, t.user_id, u.name user_name
                         FROM api_tokens t JOIN users u ON u.id=t.user_id
                         WHERE t.org_id=? AND t.project_id=? AND t.revoked_at IS NULL
                         ORDER BY coalesce(t.last_used_at, 0) DESC, t.id DESC""", (actor.org_id, project["id"])).fetchall()
    return [dict(r) for r in rows]


def revoke_api_token(db, actor: Actor, token_id: int) -> None:
    t = db.execute("SELECT * FROM api_tokens WHERE id=? AND org_id=?", (token_id, actor.org_id)).fetchone()
    if not t or (t["user_id"] != actor.user_id and not actor.is_org_admin):
        raise NotFound("Token not found.")
    with tx(db):
        db.execute("UPDATE api_tokens SET revoked_at=? WHERE id=?", (now(), token_id))
        audit(db, actor, "token.revoke", "token", token_id)


# ---------------------------------------------------------------- retention

def purge_expired(db, org_id: int | None = None) -> int:
    """Delete suggested and rejected decisions older than each project's retention period."""
    t = now()
    n = 0
    q = "SELECT id, org_id, retention_days FROM projects WHERE retention_days IS NOT NULL"
    args: tuple = ()
    if org_id is not None:
        q += " AND org_id=?"
        args = (org_id,)
    for p in db.execute(q, args).fetchall():
        cutoff = t - int(p["retention_days"]) * 86400
        with tx(db):
            cur = db.execute("DELETE FROM decisions WHERE project_id=? AND status IN ('suggested','rejected') AND updated_at < ?",
                             (p["id"], cutoff))
            if cur.rowcount:
                audit(db, None, "retention.purge", "project", p["id"], org_id=p["org_id"], deleted=cur.rowcount)
            n += cur.rowcount
    return n


def export_org(db, actor: Actor) -> dict:
    """Full data export for an organization (owner/admin)."""
    if not actor.is_org_admin:
        raise Forbidden("Only owners and admins can export organization data.")
    out = {"org": dict(db.execute("SELECT id,name,slug,created_at FROM orgs WHERE id=?", (actor.org_id,)).fetchone()), "projects": []}
    for p in db.execute("SELECT * FROM projects WHERE org_id=?", (actor.org_id,)).fetchall():
        decs = []
        for d in db.execute("SELECT * FROM decisions WHERE project_id=?", (p["id"],)).fetchall():
            dd = dict(d)
            dd["sources"] = [dict(s) for s in db.execute("SELECT * FROM decision_sources WHERE decision_id=?", (d["id"],))]
            dd["revisions"] = [dict(r) for r in db.execute("SELECT * FROM decision_revisions WHERE decision_id=?", (d["id"],))]
            decs.append(dd)
        out["projects"].append(dict(p) | {"decisions": decs})
    return out


def delete_org(db, actor: Actor) -> None:
    if actor.org_role != "owner":
        raise Forbidden("Only an owner can delete the organization.")
    with tx(db):
        db.execute("DELETE FROM orgs WHERE id=?", (actor.org_id,))
        audit(db, None, "org.delete", "org", actor.org_id, org_id=None)
