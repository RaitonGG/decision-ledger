"""Hook output, installers, remote sync with cache fallback, manual export."""
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from conftest import ROOT, free_port
from hard_decision import core, integrations
from hard_decision.db import connect


@pytest.fixture
def linked(tmp_path):
    dbp = tmp_path / "ledger.sqlite3"
    db = connect(dbp)
    a = core.ensure_local(db)
    p = core.create_project(db, a, "Shop")
    ok = core.create_decision(db, a, p, "Use PostgreSQL 16", source={"label": "Chat msg 4"})
    core.review_decision(db, a, ok, True)
    core.create_decision(db, a, p, "Pending: use MongoDB", source={"label": "Chat msg 9"})
    repo = tmp_path / "repo"
    (repo / "sub" / "dir").mkdir(parents=True)
    integrations.write_link(str(repo), "shop", db=str(dbp))
    return {"db": db, "actor": a, "project": p, "repo": repo, "dbp": dbp}


@pytest.mark.parametrize("agent,source", [("claude", "startup"), ("claude", "compact"), ("codex", "resume"), ("codex", "compact")])
def test_hook_outputs_only_approved_decisions(linked, agent, source):
    event = {"session_id": "s1", "cwd": str(linked["repo"] / "sub" / "dir"), "hook_event_name": "SessionStart", "source": source}
    out = json.loads(integrations.run_hook(agent, json.dumps(event)))
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "Use PostgreSQL 16" in ctx and "MongoDB" not in ctx
    assert len(ctx) < 10000
    log = integrations.last_hook_runs(1)[0]
    assert log["agent"] == agent and log["source"] == source and log["status"] == "ok" and log["count"] == 1


def test_hook_is_silent_outside_linked_projects(tmp_path):
    assert integrations.run_hook("claude", json.dumps({"cwd": str(tmp_path)})) == ""


def test_hook_reports_problems_instead_of_failing(tmp_path, monkeypatch):
    integrations.write_link(str(tmp_path), "shop", db=str(tmp_path / "missing.sqlite3"))
    out = json.loads(integrations.run_hook("codex", json.dumps({"cwd": str(tmp_path)})))
    assert "does not exist" in out["hookSpecificOutput"]["additionalContext"]
    (tmp_path / ".hard-decision.json").write_text("{not json")
    assert integrations.run_hook("codex", json.dumps({"cwd": str(tmp_path)})) == ""
    monkeypatch.chdir(tmp_path.parent)
    assert integrations.run_hook("claude", "garbage") == ""  # unreadable input: falls back to cwd, not linked


def test_hook_subprocess_entry_point(linked):
    """The exact command the installers write runs and prints valid JSON."""
    cmd = integrations.hook_command("claude")
    r = subprocess.run(cmd, shell=True, input=json.dumps({"cwd": str(linked["repo"]), "source": "startup"}), capture_output=True,
                       text=True, env={**os.environ}, timeout=30)
    assert r.returncode == 0, r.stderr
    assert "Use PostgreSQL 16" in json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]


def test_install_merges_and_is_idempotent(tmp_path):
    settings = tmp_path / ".claude" / "settings.local.json"
    settings.parent.mkdir()
    other = {"type": "command", "command": "echo other"}
    settings.write_text(json.dumps({"permissions": {"allow": ["Bash(ls)"]}, "hooks": {"SessionStart": [{"matcher": "startup", "hooks": [other]}],
                                                                                      "Stop": [{"hooks": [other]}]}}))
    integrations.install("claude", str(tmp_path), "local")
    integrations.install("claude", str(tmp_path), "local")
    data = json.loads(settings.read_text())
    assert data["permissions"]["allow"] == ["Bash(ls)"] and "Read(./.env)" in data["permissions"]["deny"]
    assert data["hooks"]["Stop"][0] == {"hooks": [other]} and len(data["hooks"]["Stop"]) == 2  # theirs kept, ours added once
    groups = data["hooks"]["SessionStart"]
    ours = [g for g in groups if "hard_decision hook claude" in g["hooks"][0]["command"]]
    assert len(groups) == 2 and len(ours) == 1 and "matcher" not in ours[0]  # all sources incl. compact
    assert (tmp_path / ".claude" / "settings.local.json.bak").is_file()
    integrations.uninstall("claude", str(tmp_path), "local")
    data = json.loads(settings.read_text())
    assert data["hooks"]["SessionStart"] == [{"matcher": "startup", "hooks": [other]}]
    assert data["hooks"]["Stop"] == [{"hooks": [other]}] and data["permissions"] == {"allow": ["Bash(ls)"]}


def test_codex_install_sets_context_limit(tmp_path):
    path = integrations.install("codex", str(tmp_path), "project")
    assert path == tmp_path / ".codex" / "hooks.json"
    h = json.loads(path.read_text())["hooks"]["SessionStart"][0]["hooks"][0]
    assert h["type"] == "command" and h["additionalContextLimit"] >= 2500 and "hard_decision hook codex" in h["command"]


def test_user_scope_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cc"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "cx"))
    assert integrations.install("claude", "/nowhere", "user") == tmp_path / "cc" / "settings.json"
    assert integrations.install("codex", "/nowhere", "user") == tmp_path / "cx" / "hooks.json"


def test_managed_block_replaces_only_its_section(tmp_path):
    f = tmp_path / "AGENTS.md"
    f.write_text("# Team rules\n\nBe nice.\n")
    integrations.write_managed_block(str(f), "Hard Decision: one")
    integrations.write_managed_block(str(f), "Hard Decision: two")
    text = f.read_text()
    assert text.startswith("# Team rules\n\nBe nice.") and "two" in text and "one" not in text
    assert text.count("hard-decision:start") == 1


class FakeServer(BaseHTTPRequestHandler):
    payload = None
    seen = []

    def do_GET(self):
        FakeServer.seen.append((self.path, self.headers.get("Authorization")))
        if self.headers.get("Authorization") != "Bearer dlt_good":
            self.send_response(401)
            self.end_headers()
            return
        data = json.dumps(FakeServer.payload).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


def test_remote_context_with_cache_fallback(tmp_path, monkeypatch):
    FakeServer.payload = {"project": {"name": "Team shop", "slug": "shop"}, "generated_at": 1797000000,
                          "decisions": [{"id": 7, "revision": 1, "text": "Team decision: use Go 1.24", "rationale": "", "approved_at": 1797000000,
                                         "approved_by": "Ana", "sources": [{"kind": "manual", "label": "RFC 12", "verification": "unverifiable"}]}]}
    port = free_port()
    srv = HTTPServer(("127.0.0.1", port), FakeServer)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{port}"
    integrations.write_link(str(tmp_path), "shop", server=url)
    text, st = integrations.load_context_text(str(tmp_path))
    assert "no API token" in text and st["status"] == "no-token"
    integrations.save_token(url, "dlt_good")
    cred = tmp_path / "config" / "hard-decision" / "credentials.json"
    assert oct(cred.stat().st_mode)[-3:] == "600"
    text, st = integrations.load_context_text(str(tmp_path))
    assert "use Go 1.24" in text and st["status"] == "ok"
    assert FakeServer.seen[-1][0] == "/api/v1/projects/shop/context"
    srv.shutdown()
    srv.server_close()
    text, st = integrations.load_context_text(str(tmp_path))
    assert st["status"] == "cached" and "cached copy" in text and "use Go 1.24" in text


def test_cli_context_and_write_context(linked):
    env = {**os.environ, "DL_DB": str(linked["dbp"])}
    run = lambda *a: subprocess.run([sys.executable, "-m", "hard_decision", *a], cwd=linked["repo"], env=env, capture_output=True,
                                    text=True, timeout=60)
    r = run("context")
    assert "Use PostgreSQL 16" in r.stdout and "MongoDB" not in r.stdout
    r = run("write-context", "CLAUDE.md")
    assert r.returncode == 0, r.stderr
    assert "Use PostgreSQL 16" in (linked["repo"] / "CLAUDE.md").read_text()
    r = run("doctor")
    assert "Link:" in r.stdout


def test_package_runs_from_source(tmp_path):
    r = subprocess.run([sys.executable, "-m", "hard_decision", "--version"], cwd=ROOT, capture_output=True, text=True)
    assert r.stdout.strip() == "2.0.0"
