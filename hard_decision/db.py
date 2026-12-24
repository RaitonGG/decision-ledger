"""SQLite storage, schema versions and migrations (including the v1 prototype)."""
from __future__ import annotations

import os
import shutil
import sqlite3
import time
from pathlib import Path

SCHEMA_VERSION = 5

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS orgs (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  slug TEXT NOT NULL UNIQUE,
  plan TEXT NOT NULL DEFAULT 'free',
  billing_customer_id TEXT,
  subscription_id TEXT,
  subscription_status TEXT,
  current_period_end INTEGER,
  cancel_at_period_end INTEGER NOT NULL DEFAULT 0,
  ai_consent_at INTEGER,
  ai_consent_by INTEGER,
  created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY,
  email TEXT NOT NULL UNIQUE COLLATE NOCASE,
  name TEXT NOT NULL,
  password_hash TEXT,
  is_site_admin INTEGER NOT NULL DEFAULT 0,
  disabled INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS memberships (
  org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  role TEXT NOT NULL CHECK (role IN ('owner','admin','member')),
  PRIMARY KEY (org_id, user_id)
);

CREATE TABLE IF NOT EXISTS invites (
  id INTEGER PRIMARY KEY,
  org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
  token_hash TEXT NOT NULL UNIQUE,
  email TEXT,
  role TEXT NOT NULL,
  created_by INTEGER,
  created_at INTEGER NOT NULL,
  expires_at INTEGER NOT NULL,
  used_at INTEGER
);

CREATE TABLE IF NOT EXISTS projects (
  id INTEGER PRIMARY KEY,
  org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  slug TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  ai_enabled INTEGER NOT NULL DEFAULT 0,
  auto_capture INTEGER NOT NULL DEFAULT 0,
  require_distinct_reviewer INTEGER NOT NULL DEFAULT 0,
  retention_days INTEGER,
  archived_at INTEGER,
  created_at INTEGER NOT NULL,
  UNIQUE (org_id, slug)
);

CREATE TABLE IF NOT EXISTS project_members (
  project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  role TEXT NOT NULL CHECK (role IN ('viewer','contributor','reviewer','maintainer')),
  PRIMARY KEY (project_id, user_id)
);

CREATE TABLE IF NOT EXISTS decisions (
  id INTEGER PRIMARY KEY,
  org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
  project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  text TEXT NOT NULL,
  rationale TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL CHECK (status IN ('suggested','pending','approved','rejected')),
  origin TEXT NOT NULL DEFAULT 'manual',
  revision INTEGER NOT NULL DEFAULT 1,
  approved_revision INTEGER,
  approved_by INTEGER,
  approved_at INTEGER,
  last_edited_by INTEGER,
  created_by INTEGER,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  archived_at INTEGER,
  legacy_id INTEGER
);
CREATE INDEX IF NOT EXISTS decisions_project ON decisions(project_id, status);

CREATE TABLE IF NOT EXISTS decision_sources (
  id INTEGER PRIMARY KEY,
  decision_id INTEGER NOT NULL REFERENCES decisions(id) ON DELETE CASCADE,
  org_id INTEGER NOT NULL,
  kind TEXT NOT NULL,
  label TEXT NOT NULL,
  locator TEXT NOT NULL DEFAULT '{}',
  excerpt TEXT NOT NULL DEFAULT '',
  content_sha256 TEXT,
  captured_at INTEGER NOT NULL,
  verification TEXT NOT NULL DEFAULT 'unverifiable',
  verification_note TEXT NOT NULL DEFAULT '',
  verified_at INTEGER
);

CREATE TABLE IF NOT EXISTS decision_revisions (
  id INTEGER PRIMARY KEY,
  decision_id INTEGER NOT NULL REFERENCES decisions(id) ON DELETE CASCADE,
  org_id INTEGER NOT NULL,
  revision INTEGER NOT NULL,
  text TEXT NOT NULL,
  rationale TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL,
  changed_by INTEGER,
  changed_at INTEGER NOT NULL,
  note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS audit_log (
  id INTEGER PRIMARY KEY,
  org_id INTEGER,
  actor_id INTEGER,
  action TEXT NOT NULL,
  target_type TEXT,
  target_id INTEGER,
  detail TEXT NOT NULL DEFAULT '',
  at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  csrf TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  expires_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS api_tokens (
  id INTEGER PRIMARY KEY,
  org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  project_id INTEGER REFERENCES projects(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  scope TEXT NOT NULL CHECK (scope IN ('read','write')),
  token_hash TEXT NOT NULL UNIQUE,
  created_at INTEGER NOT NULL,
  last_used_at INTEGER,
  revoked_at INTEGER
);

CREATE TABLE IF NOT EXISTS imports (
  id INTEGER PRIMARY KEY,
  org_id INTEGER NOT NULL,
  project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  kind TEXT NOT NULL,
  filename TEXT NOT NULL,
  file_sha256 TEXT NOT NULL,
  imported_by INTEGER,
  imported_at INTEGER NOT NULL,
  messages_scanned INTEGER NOT NULL DEFAULT 0,
  candidates_created INTEGER NOT NULL DEFAULT 0,
  ai_used INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS billing_events (
  event_id TEXT PRIMARY KEY,
  provider TEXT NOT NULL,
  type TEXT NOT NULL,
  org_id INTEGER,
  received_at INTEGER NOT NULL,
  outcome TEXT NOT NULL DEFAULT ''
);
"""

# v4: skills used in agent sessions, and which of two overlapping skills a person picked.
SKILL_TABLES = """
CREATE TABLE IF NOT EXISTS skill_uses (
  project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  agent TEXT NOT NULL,
  skill TEXT NOT NULL,
  session_id TEXT NOT NULL,
  last_used_at INTEGER NOT NULL,
  PRIMARY KEY (project_id, agent, skill, session_id)
);

CREATE TABLE IF NOT EXISTS skill_choices (
  id INTEGER PRIMARY KEY,
  project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  members TEXT NOT NULL,
  chosen TEXT,
  decision_id INTEGER REFERENCES decisions(id) ON DELETE CASCADE,
  decided_by INTEGER,
  decided_at INTEGER NOT NULL,
  UNIQUE (project_id, members)
);
"""
SCHEMA += SKILL_TABLES

# v5: rules that code checks before an agent's tool call runs, or before it may finish (see guard.py).
RULE_TABLES = """
CREATE TABLE IF NOT EXISTS rules (
  id INTEGER PRIMARY KEY,
  project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('no-command','no-read','no-edit','must-pass')),
  pattern TEXT NOT NULL,
  reason TEXT NOT NULL DEFAULT '',
  decision_id INTEGER REFERENCES decisions(id) ON DELETE SET NULL,
  enabled INTEGER NOT NULL DEFAULT 1,
  created_by INTEGER,
  created_at INTEGER NOT NULL
);
"""
SCHEMA += RULE_TABLES


class LegacyDatabase(Exception):
    pass


def now() -> int:
    return int(time.time())


def is_legacy_v1(db: sqlite3.Connection) -> bool:
    """The v1 prototype: a `decisions` table with (id, decision, source, status) and no meta table."""
    cols = [r[1] for r in db.execute("PRAGMA table_info(decisions)")]
    return cols[:4] == ["id", "decision", "source", "status"]


def connect(path: str | os.PathLike, *, migrate: bool = True, legacy_project: str | None = None) -> sqlite3.Connection:
    path = str(path)
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=15, isolation_level=None, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA busy_timeout=15000")
    if path != ":memory:":
        db.execute("PRAGMA journal_mode=WAL")
    if migrate:
        migrate_db(db, path, legacy_project=legacy_project)
    return db


def schema_version(db: sqlite3.Connection) -> int:
    return db.execute("PRAGMA user_version").fetchone()[0]


def migrate_db(db: sqlite3.Connection, path: str, legacy_project: str | None = None) -> None:
    version = schema_version(db)
    if version > SCHEMA_VERSION:
        raise RuntimeError(f"Database schema {version} is newer than this program ({SCHEMA_VERSION}); upgrade Hard Decision.")
    if version == SCHEMA_VERSION:
        return
    if version == 0 and is_legacy_v1(db):
        backup = backup_file_before_migration(path)
        migrate_legacy_in_place(db, project_name=legacy_project or default_project_name(path), backup_path=backup)
        return
    db.execute("BEGIN IMMEDIATE")
    try:
        if version == 0:
            for stmt in _split(SCHEMA):
                db.execute(stmt)
            db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('created_at', ?)", (str(now()),))
        if 0 < version < 3:
            # v3: per-project switch for capturing suggestions from finished agent sessions.
            db.execute("ALTER TABLE projects ADD COLUMN auto_capture INTEGER NOT NULL DEFAULT 0")
        if 0 < version < 4:
            for stmt in _split(SKILL_TABLES):
                db.execute(stmt)
        if 0 < version < 5:
            for stmt in _split(RULE_TABLES):
                db.execute(stmt)
        db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise


def _split(script: str):
    buf = []
    for line in script.splitlines():
        buf.append(line)
        if line.rstrip().endswith(";"):
            stmt = "\n".join(buf).strip()
            buf = []
            if stmt:
                yield stmt


def default_project_name(path: str) -> str:
    p = Path(path).resolve()
    return p.parent.name or "default"


def backup_file_before_migration(path: str) -> str | None:
    if path == ":memory:" or not os.path.exists(path):
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = f"{path}.pre-v2-{stamp}.bak"
    n = 1
    while os.path.exists(dest):
        dest = f"{path}.pre-v2-{stamp}-{n}.bak"
        n += 1
    src = sqlite3.connect(path)
    try:
        out = sqlite3.connect(dest)
        with out:
            src.backup(out)
        out.close()
    finally:
        src.close()
    return dest


def migrate_legacy_in_place(db: sqlite3.Connection, project_name: str, backup_path: str | None) -> dict:
    """Upgrade a v1 prototype database in place. Every row is preserved.

    The v1 table is renamed to `legacy_v1_decisions` and kept unchanged, so the
    original data stays available for inspection after migration.
    """
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute("ALTER TABLE decisions RENAME TO legacy_v1_decisions")
        for stmt in _split(SCHEMA):
            db.execute(stmt)
        result = _copy_legacy_rows(db, "legacy_v1_decisions", project_name)
        db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('migrated_from_v1_at', ?)", (str(now()),))
        if backup_path:
            db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('v1_backup_path', ?)", (backup_path,))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    result["backup_path"] = backup_path
    return result


def import_legacy_file(db: sqlite3.Connection, legacy_path: str, org_id: int, project_id: int, actor_id: int | None) -> dict:
    """Copy rows from a separate v1 prototype file into an existing v2 ledger. Never modifies the source file."""
    src = sqlite3.connect(f"file:{legacy_path}?mode=ro", uri=True)
    try:
        if not is_legacy_v1(src):
            raise LegacyDatabase(f"{legacy_path} is not a v1 Hard Decision database")
        rows = src.execute("SELECT id, decision, source, status FROM decisions ORDER BY id").fetchall()
    finally:
        src.close()
    db.execute("BEGIN IMMEDIATE")
    try:
        counts = _insert_legacy_rows(db, rows, org_id, project_id, actor_id, label_prefix=os.path.basename(legacy_path))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return counts


def _copy_legacy_rows(db, table: str, project_name: str) -> dict:
    from .core import slugify
    t = now()
    org_id = db.execute("INSERT INTO orgs(name,slug,created_at) VALUES ('Local','local',?)", (t,)).lastrowid
    user_id = db.execute("INSERT INTO users(email,name,created_at) VALUES ('local@localhost','Local user',?)", (t,)).lastrowid
    db.execute("INSERT INTO memberships(org_id,user_id,role) VALUES (?,?, 'owner')", (org_id, user_id))
    project_id = db.execute("INSERT INTO projects(org_id,name,slug,created_at) VALUES (?,?,?,?)",
                            (org_id, project_name, slugify(project_name), t)).lastrowid
    rows = db.execute(f"SELECT id, decision, source, status FROM {table} ORDER BY id").fetchall()
    counts = _insert_legacy_rows(db, rows, org_id, project_id, user_id, label_prefix="v1 ledger", preserve_ids=True)
    counts.update(org_id=org_id, project_id=project_id)
    return counts


def _insert_legacy_rows(db, rows, org_id, project_id, actor_id, label_prefix, preserve_ids=False) -> dict:
    import json
    t = now()
    counts = {"migrated": 0, "approved": 0, "pending": 0, "rejected": 0}
    for row in rows:
        legacy_id, text, source, status = row[0], row[1], row[2], row[3]
        status = status if status in ("pending", "approved", "rejected") else "pending"
        dec_id = db.execute(
            """INSERT INTO decisions(id,org_id,project_id,text,status,origin,revision,approved_revision,approved_by,approved_at,
                   last_edited_by,created_by,created_at,updated_at,legacy_id)
               VALUES (?,?,?,?,?, 'legacy', 1, ?, NULL, ?, NULL, ?, ?, ?, ?)""",
            (legacy_id if preserve_ids else None, org_id, project_id, text, status, 1 if status == "approved" else None,
             t if status == "approved" else None, actor_id, t, t, legacy_id)).lastrowid
        db.execute(
            """INSERT INTO decision_sources(decision_id,org_id,kind,label,locator,excerpt,captured_at,verification,verification_note)
               VALUES (?,?,'legacy',?,?, '', ?, 'unverifiable', ?)""",
            (dec_id, org_id, source, json.dumps({"legacy_id": legacy_id, "from": label_prefix}), t,
             "Reference was typed by a person in the v1 ledger; it was never checked against a conversation."))
        db.execute(
            "INSERT INTO decision_revisions(decision_id,org_id,revision,text,status,changed_by,changed_at,note) VALUES (?,?,1,?,?,?,?,?)",
            (dec_id, org_id, text, status, actor_id, t, f"Migrated from v1 decision {legacy_id} ({status})"))
        counts["migrated"] += 1
        counts[status] += 1
    db.execute("INSERT INTO audit_log(org_id,actor_id,action,target_type,target_id,detail,at) VALUES (?,?,?,?,?,?,?)",
               (org_id, actor_id, "legacy.migrate", "project", project_id, json.dumps({k: v for k, v in counts.items()}), t))
    return counts


def backup(db_path: str, dest: str) -> dict:
    """Consistent online backup using SQLite's backup API, plus integrity check of the copy."""
    import hashlib
    Path(dest).parent.mkdir(parents=True, exist_ok=True)
    tmp = dest + ".partial"
    src = sqlite3.connect(db_path)
    try:
        out = sqlite3.connect(tmp)
        src.backup(out)
        ok = out.execute("PRAGMA integrity_check").fetchone()[0]
        ver = out.execute("PRAGMA user_version").fetchone()[0]
        out.execute("PRAGMA journal_mode=DELETE")
        out.close()
    finally:
        src.close()
    if ok != "ok":
        os.remove(tmp)
        raise RuntimeError(f"backup integrity check failed: {ok}")
    os.replace(tmp, dest)
    os.chmod(dest, 0o600)
    digest = hashlib.sha256(Path(dest).read_bytes()).hexdigest()
    return {"path": dest, "sha256": digest, "schema_version": ver, "bytes": os.path.getsize(dest)}


def verify_backup(path: str) -> dict:
    if not os.path.exists(path):
        raise FileNotFoundError(path)
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        ok = con.execute("PRAGMA integrity_check").fetchone()[0]
        ver = con.execute("PRAGMA user_version").fetchone()[0]
        legacy = ver == 0 and is_legacy_v1(con)
        n = con.execute("SELECT count(*) FROM decisions").fetchone()[0] if (ver or legacy) else 0
    finally:
        con.close()
    if ok != "ok":
        raise RuntimeError(f"integrity check failed: {ok}")
    if ver > SCHEMA_VERSION:
        raise RuntimeError(f"backup schema {ver} is newer than this program supports")
    if ver == 0 and not legacy:
        raise RuntimeError("file is not a Hard Decision database")
    return {"schema_version": ver, "legacy_v1": legacy, "decisions": n}


def restore(backup_path: str, db_path: str) -> dict:
    """Replace the live database with a verified backup. The current database is saved first."""
    info = verify_backup(backup_path)
    saved = None
    if os.path.exists(db_path):
        saved = f"{db_path}.before-restore-{time.strftime('%Y%m%d-%H%M%S')}.bak"
        backup(db_path, saved)
    tmp = db_path + ".restoring"
    src = sqlite3.connect(f"file:{backup_path}?mode=ro", uri=True)
    try:
        out = sqlite3.connect(tmp)
        src.backup(out)
        out.close()
    finally:
        src.close()
    for suffix in ("-wal", "-shm"):
        if os.path.exists(db_path + suffix):
            os.remove(db_path + suffix)
    os.replace(tmp, db_path)
    os.chmod(db_path, 0o600)
    con = connect(db_path)  # upgrades legacy/v1 backups through the normal migration path
    con.close()
    info["saved_previous"] = saved
    return info


def copy_file(src: str, dst: str) -> None:
    shutil.copy2(src, dst)
