"""One-command setup and suggestions from finished agent sessions (SessionEnd / PreCompact hooks)."""
import json
import os
import shutil
import sqlite3

import pytest

from conftest import FIXTURES
from decision_ledger import cli, core, db as dbm, integrations
from decision_ledger.db import connect


@pytest.fixture
def folder(tmp_path, monkeypatch):
    repo = tmp_path / "shop-api"
    repo.mkdir()
    monkeypatch.chdir(repo)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    return repo, str(tmp_path / "ledger.sqlite3")


def _project(dbp, slug):
    con = connect(dbp)
    try:
        return dict(con.execute("SELECT * FROM projects WHERE slug=?", (slug,)).fetchone())
    finally:
        con.close()


def test_setup_creates_project_links_folder_installs_hooks_and_turns_capture_on(folder, capsys):
    repo, dbp = folder
    cli.main(["--db", dbp, "setup", "--agent", "all"])
    out = capsys.readouterr().out
    p = _project(dbp, "shop-api")
    assert p["name"] == "shop-api" and p["auto_capture"] == 1
    link = json.loads((repo / ".decision-ledger.json").read_text())
    assert link == {"project": "shop-api", "db": dbp}
    claude = json.loads((repo / ".claude" / "settings.local.json").read_text())["hooks"]
    codex = json.loads((integrations.codex_hooks_path(str(repo), "user")).read_text())["hooks"]
    for hooks in (claude, codex):
        assert set(hooks) == {"SessionStart", "SessionEnd", "PreCompact"}
        assert "decision_ledger capture" in hooks["SessionEnd"][0]["hooks"][0]["command"]
        assert "decision_ledger hook" in hooks["SessionStart"][0]["hooks"][0]["command"]
    assert "SUGGESTIONS" in out and "Nothing is sent anywhere" in out

    # Running it again reuses the project and does not duplicate hooks; --no-capture turns capture off.
    cli.main(["--db", dbp, "setup", "--agent", "claude", "--no-capture"])
    assert _project(dbp, "shop-api")["auto_capture"] == 0
    claude = json.loads((repo / ".claude" / "settings.local.json").read_text())["hooks"]
    assert all(len(claude[e]) == 1 for e in ("SessionStart", "SessionEnd", "PreCompact"))
    con = connect(dbp)
    assert con.execute("SELECT count(*) FROM projects").fetchone()[0] == 1
    con.close()


def test_setup_with_name_uses_an_existing_project(folder):
    repo, dbp = folder
    cli.main(["--db", dbp, "init-project", "Potato"])
    cli.main(["--db", dbp, "setup", "--name", "Potato", "--agent", "claude"])
    assert json.loads((repo / ".decision-ledger.json").read_text())["project"] == "potato"
    con = connect(dbp)
    assert [r["slug"] for r in con.execute("SELECT slug FROM projects")] == ["potato"]
    con.close()


def test_uninstall_removes_all_our_hooks_and_keeps_others(folder):
    repo, _ = folder
    settings = repo / ".claude" / "settings.local.json"
    settings.parent.mkdir()
    other = {"type": "command", "command": "echo mine"}
    settings.write_text(json.dumps({"hooks": {"SessionEnd": [{"hooks": [other]}]}}))
    integrations.install("claude", str(repo), "local")
    assert len(json.loads(settings.read_text())["hooks"]["SessionEnd"]) == 2
    integrations.uninstall("claude", str(repo), "local")
    assert json.loads(settings.read_text())["hooks"] == {"SessionEnd": [{"hooks": [other]}]}


def _event(repo, transcript, name="SessionEnd"):
    return json.dumps({"cwd": str(repo), "transcript_path": str(transcript), "hook_event_name": name, "session_id": "s1"})


def test_capture_hook_does_nothing_unless_switched_on(folder, tmp_path):
    repo, dbp = folder
    started = []
    assert integrations.run_capture("claude", _event(repo, "/nope"), spawn=started.append)["status"] == "not-linked"
    cli.main(["--db", dbp, "setup", "--agent", "claude", "--no-capture"])
    t = tmp_path / "t.jsonl"
    shutil.copy(FIXTURES / "claude_code_session.jsonl", t)
    assert integrations.run_capture("claude", _event(repo, t), spawn=started.append)["status"] == "capture-off"
    assert integrations.run_capture("claude", _event(repo, tmp_path / "missing.jsonl"), spawn=started.append)["status"] == "no-transcript"
    assert started == []

    con = connect(dbp)
    con.execute("UPDATE projects SET auto_capture=1")
    con.close()
    r = integrations.run_capture("claude", _event(repo, t, "PreCompact"), spawn=started.append)
    assert r["status"] == "started" and len(started) == 1
    argv = started[0]
    assert argv[argv.index("--transcript") + 1] == str(t) and argv[argv.index("--slug") + 1] == "shop-api"
    log = [json.loads(l) for l in (integrations.cache_dir() / "hook-log.jsonl").read_text().splitlines()]
    assert log[-1]["source"] == "PreCompact" and log[-1]["status"] == "started"


def test_capture_hook_skips_team_server_links(folder, tmp_path):
    repo, _ = folder
    integrations.write_link(str(repo), "x", server="https://ledger.example")
    t = tmp_path / "t.jsonl"
    t.write_text("{}\n")
    assert integrations.run_capture("claude", _event(repo, t), spawn=lambda a: None)["status"] == \
        "capture-not-supported-for-team-server"


def test_capture_worker_adds_suggestions_once(folder, tmp_path):
    repo, dbp = folder
    cli.main(["--db", dbp, "setup", "--agent", "claude"])
    t = tmp_path / "session.jsonl"
    shutil.copy(FIXTURES / "claude_code_session.jsonl", t)
    r = integrations.capture_transcript(dbp, "shop-api", str(t))
    assert r["status"] == "ok" and r["created"] >= 1
    con = connect(dbp)
    rows = con.execute("SELECT status, origin FROM decisions").fetchall()
    assert rows and all(x["status"] == "suggested" and x["origin"] == "import_heuristic" for x in rows)
    src = con.execute("SELECT verification, locator FROM decision_sources LIMIT 1").fetchone()
    assert src["verification"] == "verified" and json.loads(src["locator"])["path"] == str(t)
    n = len(rows)
    con.close()
    # The same transcript again (SessionEnd after PreCompact) changes nothing.
    assert integrations.capture_transcript(dbp, "shop-api", str(t))["status"] == "unchanged"
    # A longer transcript adds only new suggestions; rejected or existing ones are not repeated.
    with open(t, "a") as f:
        f.write(json.dumps({"type": "user", "uuid": "u9", "message": {"role": "user",
                "content": "From now on we always use pnpm instead of npm for this repo."}}) + "\n")
    r = integrations.capture_transcript(dbp, "shop-api", str(t))
    con = connect(dbp)
    assert r["status"] == "ok" and con.execute("SELECT count(*) FROM decisions").fetchone()[0] == n + r["created"]
    assert con.execute("SELECT count(*) FROM decisions WHERE status='approved'").fetchone()[0] == 0
    con.close()


def test_capture_worker_respects_switch_and_archive(folder, tmp_path):
    repo, dbp = folder
    cli.main(["--db", dbp, "setup", "--agent", "claude"])
    t = tmp_path / "s.jsonl"
    shutil.copy(FIXTURES / "claude_code_session.jsonl", t)
    con = connect(dbp)
    con.execute("UPDATE projects SET archived_at=1")
    con.close()
    assert integrations.capture_transcript(dbp, "shop-api", str(t))["status"] == "capture-off"


def test_v2_database_is_upgraded_with_capture_off(tmp_path):
    path = str(tmp_path / "old.sqlite3")
    con = connect(path)
    a = core.ensure_local(con)
    core.create_project(con, a, "Old")
    # Recreate a v2 projects table (no auto_capture column).
    con.executescript("""
        PRAGMA foreign_keys=OFF;
        CREATE TABLE p2 AS SELECT id, org_id, name, slug, description, ai_enabled, require_distinct_reviewer,
                                  retention_days, archived_at, created_at FROM projects;
        DROP TABLE projects; ALTER TABLE p2 RENAME TO projects; PRAGMA user_version=2;""")
    con.close()
    con = connect(path)
    assert dbm.schema_version(con) == dbm.SCHEMA_VERSION == 3
    assert con.execute("SELECT auto_capture FROM projects WHERE slug='old'").fetchone()[0] == 0
    con.close()



def test_capture_is_not_limited_by_the_browser_upload_size(folder, tmp_path, monkeypatch):
    repo, dbp = folder
    cli.main(["--db", dbp, "setup", "--agent", "claude"])
    t = tmp_path / "big.jsonl"
    shutil.copy(FIXTURES / "claude_code_session.jsonl", t)
    with open(t, "a") as f:  # pad past a 1 MB upload limit with tool output lines
        line = json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "x" * 5000}]}})
        f.write((line + "\n") * 300)
    from decision_ledger import config
    cfg = config.load(max_upload_mb=1)
    assert integrations.capture_transcript(dbp, "shop-api", str(t), cfg=cfg)["status"] == "ok"
