"""One-command setup and suggestions from finished agent sessions (SessionEnd / PreCompact hooks)."""
import json
import os
import shutil
import sqlite3

import pytest

from conftest import FIXTURES
from hard_decision import cli, core, db as dbm, integrations
from hard_decision.db import connect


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
    link = json.loads((repo / ".hard-decision.json").read_text())
    assert link == {"project": "shop-api", "db": dbp}
    claude = json.loads((repo / ".claude" / "settings.local.json").read_text())["hooks"]
    codex = json.loads((integrations.codex_hooks_path(str(repo), "user")).read_text())["hooks"]
    for hooks in (claude, codex):
        assert set(hooks) == {"SessionStart", "SessionEnd", "PreCompact", "PreToolUse", "Stop"}
        assert "hard_decision capture" in hooks["SessionEnd"][0]["hooks"][0]["command"]
        assert "hard_decision hook" in hooks["SessionStart"][0]["hooks"][0]["command"]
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
    assert json.loads((repo / ".hard-decision.json").read_text())["project"] == "potato"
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


def test_capture_hook_for_team_server_needs_a_saved_token(folder, tmp_path):
    repo, _ = folder
    integrations.write_link(str(repo), "x", server="https://ledger.example")
    t = tmp_path / "t.jsonl"
    t.write_text("{}\n")
    assert integrations.run_capture("claude", _event(repo, t), spawn=lambda a: None)["status"] == "no-token"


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
    assert dbm.schema_version(con) == dbm.SCHEMA_VERSION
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
    from hard_decision import config
    cfg = config.load(max_upload_mb=1)
    assert integrations.capture_transcript(dbp, "shop-api", str(t), cfg=cfg)["status"] == "ok"


# ---------------------------------------------------------------- team servers

def _team_server(server):
    """A self-hosted server with one project, plus a write token and a read token for it."""
    from hard_decision import auth
    url, app = server(edition="selfhost")
    con = connect(app.cfg.db_path)
    uid = core.create_user(con, "dev@team.test", "Dev", auth.hash_password("correct horse battery"), site_admin=True)
    actor = core.actor_for(con, uid, core.create_org(con, "Team", uid))
    p = core.create_project(con, actor, "Shop API")
    tokens = {s: core.create_api_token(con, actor, s, s, p) for s in ("write", "read")}
    con.commit()
    return url, con, actor, p, tokens


def test_connect_command_links_folder_to_a_team_server(folder, server, capsys):
    repo, _ = folder
    url, con, actor, p, tokens = _team_server(server)
    cli.main(["connect", f"{url}/p/shop-api", "--token", tokens["write"], "--agent", "claude"])
    out = capsys.readouterr().out
    assert 'Connected' in out and '"Shop API"' in out and "switched off for this project" in out
    link = json.loads((repo / ".hard-decision.json").read_text())
    assert link == {"project": "shop-api", "server": url}
    hooks = json.loads((repo / ".claude" / "settings.local.json").read_text())["hooks"]
    assert set(hooks) == {"SessionStart", "SessionEnd", "PreCompact", "PreToolUse", "Stop"}
    assert integrations._token_for(url, "shop-api") == tokens["write"] and integrations._token_for(url) is None
    # The SessionStart hook now reads approved decisions from the server.
    d = core.create_decision(con, actor, p, "Use PostgreSQL 16 for the main database", source={"label": "kickoff"})
    core.review_decision(con, actor, d, True)
    con.commit()
    ctx = json.loads(integrations.run_hook("claude", json.dumps({"cwd": str(repo), "source": "startup"})))
    assert "Use PostgreSQL 16" in ctx["hookSpecificOutput"]["additionalContext"]


def test_connect_refuses_bad_token_and_changes_nothing(folder, server):
    repo, _ = folder
    url, *_ = _team_server(server)
    with pytest.raises(SystemExit) as e:
        cli.main(["connect", f"{url}/p/shop-api", "--token", "dlt_wrong", "--agent", "claude"])
    assert "did not accept that token" in str(e.value)
    assert not (repo / ".hard-decision.json").exists() and not (repo / ".claude").exists()
    with pytest.raises(SystemExit) as e:
        cli.main(["connect", url, "--token", "x"])
    assert "no project in it" in str(e.value)


def test_team_server_capture_sends_only_redacted_candidates(folder, server, tmp_path):
    repo, _ = folder
    url, con, actor, p, tokens = _team_server(server)
    cli.main(["connect", f"{url}/p/shop-api", "--token", tokens["write"], "--agent", "claude"])
    t = tmp_path / "session.jsonl"
    shutil.copy(FIXTURES / "claude_code_session.jsonl", t)
    started = []
    assert integrations.run_capture("claude", _event(repo, t), spawn=started.append)["status"] == "started"
    assert started[0][started[0].index("--server") + 1] == url and "--db" not in started[0]

    # Off on the server: nothing is scanned or sent.
    sent = []
    def spy(server_url, path, token, body=None, timeout=15.0):
        sent.append((path, body))
        return integrations.api_call(server_url, path, token, body, timeout)
    assert integrations.capture_remote(url, "shop-api", str(t), call=spy)["status"] == "capture-off"
    assert [b for _, b in sent] == [None]

    core.update_project_settings(con, actor, p, auto_capture=1)
    con.commit()
    r = integrations.capture_remote(url, "shop-api", str(t), call=spy)
    assert r["status"] == "ok" and r["created"] >= 2
    body = sent[-1][1]
    assert set(body) == {"kind", "filename", "file_sha256", "messages", "candidates"}  # no transcript text beyond candidates
    rows = con.execute("SELECT d.text, d.status, d.origin, s.verification, s.label FROM decisions d JOIN decision_sources s "
                       "ON s.decision_id=d.id WHERE d.project_id=?", (p["id"],)).fetchall()
    assert len(rows) == r["created"] and {x["status"] for x in rows} == {"suggested"} and {x["origin"] for x in rows} == {"capture"}
    assert any("Never add an ORM" in x["text"] for x in rows) and all("Dev's computer" in x["label"] for x in rows)
    assert core.context_payload(con, actor, p)["decisions"] == []  # suggestions never reach agents
    # Same session again: recognised on this computer, nothing sent.
    n = len(sent)
    assert integrations.capture_remote(url, "shop-api", str(t), call=spy)["status"] == "unchanged"
    assert len(sent) == n + 1


def test_team_server_capture_needs_a_write_token_and_respects_local_opt_out(folder, server, tmp_path):
    repo, _ = folder
    url, con, actor, p, tokens = _team_server(server)
    core.update_project_settings(con, actor, p, auto_capture=1)
    con.commit()
    t = tmp_path / "session.jsonl"
    shutil.copy(FIXTURES / "claude_code_session.jsonl", t)
    cli.main(["connect", f"{url}/p/shop-api", "--token", tokens["read"], "--agent", "claude"])
    assert integrations.capture_remote(url, "shop-api", str(t))["status"] == "token-read-only"
    cli.main(["connect", f"{url}/p/shop-api", "--token", tokens["write"], "--agent", "claude", "--no-capture"])
    assert integrations.run_capture("claude", _event(repo, t), spawn=lambda a: None)["status"] == "capture-off"
    assert con.execute("SELECT count(*) FROM decisions").fetchone()[0] == 0


def test_server_redacts_and_dedupes_submitted_suggestions(server):
    from hard_decision import importers
    url, con, actor, p, tokens = _team_server(server)
    core.update_project_settings(con, actor, p, auto_capture=1)
    p = core.get_project(con, actor, "shop-api")
    payload = {"kind": "claude_code", "filename": "../../etc/x.jsonl", "file_sha256": "a" * 64, "messages": 3, "candidates": [
        {"text": "From now on use the key sk-ant-abcdefghijklmnopqrstu for staging", "excerpt": "mail me at a@b.test", "line": 4},
        {"text": "From now on use the key sk-ant-abcdefghijklmnopqrstu for staging", "excerpt": "", "line": 9}, "junk"]}
    r = importers.add_remote_suggestions(con, actor, p, payload)
    assert r == {"status": "ok", "created": 1, "duplicates_skipped": 1}
    row = con.execute("SELECT d.text, s.excerpt, s.locator FROM decisions d JOIN decision_sources s ON s.decision_id=d.id").fetchone()
    assert "sk-ant" not in row["text"] and "a@b.test" not in row["excerpt"] and json.loads(row["locator"])["filename"] == "x.jsonl"
    assert importers.add_remote_suggestions(con, actor, p, payload)["status"] == "unchanged"
