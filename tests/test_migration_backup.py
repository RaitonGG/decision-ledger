"""Migration from the v1 prototype (created with the original script) and backup/restore."""
import json
import os
import sqlite3
import subprocess
import sys

import pytest

from conftest import ROOT
from decision_ledger import core, db as dbm

V1 = ROOT / "legacy" / "ledger_v1.py"
SHIM = ROOT / "ledger.py"


def v1(cwd, *args):
    return subprocess.run([sys.executable, str(V1), *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


def shim(cwd, *args, check=True):
    return subprocess.run([sys.executable, str(SHIM), *args], cwd=cwd, capture_output=True, text=True, check=check,
                          env={**os.environ, "XDG_CACHE_HOME": str(cwd / ".cache")})


@pytest.fixture
def v1_project(tmp_path):
    proj = tmp_path / "shop"
    proj.mkdir()
    v1(proj, "add", "Keep self-hosting free of subscription requirements", "--source", "Conversation 2026-12-19, message 42")
    v1(proj, "add", "Use SQLite", "--source", "msg 7")
    v1(proj, "add", "Use Mongo", "--source", "msg 9")
    v1(proj, "add", "Unicode ✓ décision", "--source", "msg 11")
    v1(proj, "approve", "1")
    v1(proj, "reject", "3")
    v1(proj, "delete", "2")
    return proj


def test_v1_database_upgrades_in_place_with_every_row(v1_project):
    path = v1_project / ".decision-ledger.sqlite3"
    before = sqlite3.connect(path).execute("SELECT id,decision,source,status FROM decisions ORDER BY id").fetchall()
    out = json.loads(shim(v1_project, "list").stdout)
    assert [(d["id"], d["decision"], d["source"], d["status"]) for d in out] == before
    # A backup of the untouched v1 file exists and still opens with the v1 schema.
    backups = list(v1_project.glob(".decision-ledger.sqlite3.pre-v2-*.bak"))
    assert len(backups) == 1
    assert sqlite3.connect(backups[0]).execute("SELECT id,decision,source,status FROM decisions ORDER BY id").fetchall() == before
    con = dbm.connect(path)
    assert dbm.schema_version(con) == dbm.SCHEMA_VERSION
    assert con.execute("SELECT count(*) FROM legacy_v1_decisions").fetchone()[0] == len(before)
    p = con.execute("SELECT * FROM projects").fetchone()
    assert p["name"] == "shop"
    src = con.execute("SELECT * FROM decision_sources WHERE decision_id=1").fetchone()
    assert src["kind"] == "legacy" and src["verification"] == "unverifiable"
    # Only the approved v1 decision reaches agents.
    assert [r["id"] for r in core.approved_for_context(con, p["id"])] == [1]


def test_v1_commands_keep_working_after_migration(v1_project):
    assert "# Approved project decisions" in shim(v1_project, "export").stdout
    assert "Keep self-hosting free" in shim(v1_project, "export").stdout
    shim(v1_project, "add", "Use Postgres", "--source", "msg 12")
    shim(v1_project, "approve", "5")
    shim(v1_project, "edit", "1", "Keep self-hosting free of any subscription", "--source", "msg 43")
    exported = shim(v1_project, "export").stdout
    assert "Use Postgres" in exported and "subscription" not in exported  # edited decision awaits review
    pend = json.loads(shim(v1_project, "list", "--status", "pending").stdout)
    assert [d["id"] for d in pend] == [1, 4]  # 4 was already pending in v1
    assert shim(v1_project, "delete", "999", check=False).returncode != 0
    # Migration runs once.
    assert len(list(v1_project.glob("*.bak"))) == 1


def test_import_legacy_file_into_central_ledger_without_modifying_it(v1_project, db, local):
    a, p = local
    path = v1_project / ".decision-ledger.sqlite3"
    digest = path.read_bytes()
    r = dbm.import_legacy_file(db, str(path), a.org_id, p["id"], a.user_id)
    assert r == {"migrated": 3, "approved": 1, "pending": 1, "rejected": 1}
    assert path.read_bytes() == digest
    rows = db.execute("SELECT legacy_id,status FROM decisions WHERE project_id=? ORDER BY legacy_id", (p["id"],)).fetchall()
    assert [tuple(r) for r in rows] == [(1, "approved"), (3, "rejected"), (4, "pending")]


def test_import_legacy_rejects_non_v1_file(tmp_path, db, local):
    a, p = local
    other = tmp_path / "other.sqlite3"
    sqlite3.connect(other).execute("CREATE TABLE x(y)")
    with pytest.raises(dbm.LegacyDatabase):
        dbm.import_legacy_file(db, str(other), a.org_id, p["id"], a.user_id)


def test_refuses_newer_schema(tmp_path):
    path = tmp_path / "future.sqlite3"
    con = sqlite3.connect(path)
    con.execute("PRAGMA user_version=99")
    con.close()
    with pytest.raises(RuntimeError, match="newer"):
        dbm.connect(path)


def test_backup_verify_restore_roundtrip(tmp_path, db, local):
    a, p = local
    d = core.create_decision(db, a, p, "Before backup", source={"label": "x"})
    core.review_decision(db, a, d, True)
    live = db.execute("PRAGMA database_list").fetchone()["file"]
    info = dbm.backup(live, str(tmp_path / "b" / "backup.sqlite3"))
    assert info["schema_version"] == dbm.SCHEMA_VERSION and len(info["sha256"]) == 64
    assert oct(os.stat(info["path"]).st_mode)[-3:] == "600"
    core.create_decision(db, a, p, "After backup", source={"label": "y"})
    db.close()
    res = dbm.restore(info["path"], live)
    assert res["decisions"] == 1 and os.path.exists(res["saved_previous"])
    con = dbm.connect(live)
    assert [r["text"] for r in con.execute("SELECT text FROM decisions")] == ["Before backup"]
    # The pre-restore copy keeps the newer data.
    assert dbm.verify_backup(res["saved_previous"])["decisions"] == 2


def test_restore_refuses_corrupt_or_foreign_files(tmp_path):
    bad = tmp_path / "bad.sqlite3"
    bad.write_bytes(b"not a database at all" * 100)
    with pytest.raises(Exception):
        dbm.verify_backup(str(bad))
    foreign = tmp_path / "foreign.sqlite3"
    sqlite3.connect(foreign).execute("CREATE TABLE t(x)")
    with pytest.raises(RuntimeError, match="not a Decision Ledger"):
        dbm.verify_backup(str(foreign))


def test_restore_of_v1_backup_upgrades_it(v1_project, tmp_path):
    target = tmp_path / "restored.sqlite3"
    dbm.restore(str(v1_project / ".decision-ledger.sqlite3"), str(target))
    con = dbm.connect(target)
    assert dbm.schema_version(con) == dbm.SCHEMA_VERSION
    assert con.execute("SELECT count(*) FROM decisions").fetchone()[0] == 3


def test_cli_backup_and_restore(tmp_path):
    env = {**os.environ, "DL_DB": str(tmp_path / "l.sqlite3")}
    run = lambda *a, **kw: subprocess.run([sys.executable, "-m", "decision_ledger", *a], cwd=ROOT, env=env, capture_output=True,
                                          text=True, **kw)
    assert run("--project", "x", "add", "keep me", "--source", "s").returncode == 0
    out = json.loads(run("backup", "--out", str(tmp_path / "bk.sqlite3")).stdout)
    assert run("--project", "x", "delete", "1").returncode == 0
    assert run("restore", out["path"], input="n\n").returncode != 0  # declined at the prompt
    r = run("restore", out["path"], "--yes")
    assert r.returncode == 0, r.stderr
    assert "keep me" in run("--project", "x", "list").stdout


def test_first_admin_of_a_server_takes_over_the_migrated_ledger(v1_project, monkeypatch):
    """Moving a v1 (or local-edition) ledger onto a self-hosted server must not strand its decisions."""
    from decision_ledger import auth, cli
    path = str(v1_project / ".decision-ledger.sqlite3")
    con = dbm.connect(path)  # migrates in place
    monkeypatch.setenv("DL_ADMIN_PASSWORD", "correct horse battery")
    cli.main(["--db", path, "create-admin", "admin@team.test", "--org-name", "Shop team"])
    con = dbm.connect(path)
    uid = con.execute("SELECT id FROM users WHERE email='admin@team.test'").fetchone()["id"]
    orgs = con.execute("SELECT o.* FROM orgs o JOIN memberships m ON m.org_id=o.id WHERE m.user_id=?", (uid,)).fetchall()
    assert len(orgs) == 1 and orgs[0]["name"] == "Shop team"
    actor = core.actor_for(con, uid, orgs[0]["id"])
    p = core.list_projects(con, actor)[0]
    assert p["name"] == "shop"
    ids = sorted(d["id"] for d in core.list_decisions(con, actor, p))
    assert ids == [1, 3, 4]  # v1 ids kept; 2 was deleted in v1
    # The passwordless built-in user no longer belongs to the organization.
    members = con.execute("SELECT u.email FROM memberships m JOIN users u ON u.id=m.user_id WHERE m.org_id=?",
                          (orgs[0]["id"],)).fetchall()
    assert [m["email"] for m in members] == ["admin@team.test"]
    # A second administrator does not take it over again.
    uid2 = core.create_user(con, "other@team.test", "Other", auth.hash_password("another long password"))
    assert core.adopt_local_org(con, uid2, "Hijack") is None
