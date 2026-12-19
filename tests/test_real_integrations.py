"""Checks against the real Claude Code and Codex CLIs (not mocks).

Claude Code: runs whenever a `claude` binary is found (or DL_CLAUDE_BIN is set). It uses a throwaway
CLAUDE_CONFIG_DIR, so nothing touches your own ~/.claude, and it needs no login: Claude Code runs
SessionStart hooks and writes the hook's additionalContext into the session transcript before the
model call, which is what this test reads.

Codex: opt-in with DL_REAL_CODEX=1, because Codex runs hooks only for a logged-in session and the
test makes one real model call on your Codex account. The hook is passed for this one invocation
with `-c hooks.SessionStart=...` and `--dangerously-bypass-hook-trust` (the documented flag for
vetted automation), with --ephemeral so no session file is kept. Your config files are not changed.
"""
import glob
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from decision_ledger import cli, integrations

pytestmark = pytest.mark.integration

APPROVED = "The release codename is HERON-5521."
PENDING = "The release codename is OSPREY-0001."


def _find_claude():
    if os.environ.get("DL_CLAUDE_BIN"):
        return os.environ["DL_CLAUDE_BIN"]
    found = shutil.which("claude")
    if found:
        return found
    apps = sorted(glob.glob(os.path.expanduser(
        "~/Library/Application Support/Claude/claude-code/*/*/claude.app/Contents/MacOS/claude")))
    return apps[-1] if apps else None


def _find_codex():
    if os.environ.get("DL_CODEX_BIN"):
        return os.environ["DL_CODEX_BIN"]
    found = shutil.which("codex")
    if found:
        return found
    app = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"
    return app if os.path.exists(app) else None


@pytest.fixture
def ledger_project(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    dbp = str(tmp_path / "ledger.sqlite3")
    run = lambda *a: cli.main(["--db", dbp, *a])
    run("init-project", "real-check")
    cli.main(["--db", dbp, "--project", "real-check", "add", APPROVED, "--source", "real integration fixture"])
    cli.main(["--db", dbp, "--project", "real-check", "add", PENDING, "--source", "real integration fixture"])
    run("approve", "1")
    monkeypatch.chdir(proj)
    run("link", "real-check")
    assert json.loads((proj / ".decision-ledger.json").read_text())["db"] == dbp
    return proj, dbp


def _version(binary):
    try:
        return subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=30).stdout.strip()
    except Exception:
        return "unknown"


def test_claude_code_sessionstart_hook_injects_only_approved(ledger_project, tmp_path):
    claude = _find_claude()
    if not claude:
        pytest.skip("Claude Code CLI not found (set DL_CLAUDE_BIN)")
    proj, _ = ledger_project
    integrations.install("claude", str(proj), "project")
    cfg = tmp_path / "claude-config"
    cfg.mkdir()
    env = {**os.environ, "CLAUDE_CONFIG_DIR": str(cfg)}
    env.pop("ANTHROPIC_API_KEY", None)
    subprocess.run([claude, "-p", "Reply OK"], cwd=proj, env=env, stdin=subprocess.DEVNULL,
                   capture_output=True, text=True, timeout=180)
    transcripts = list(cfg.glob("projects/*/*.jsonl"))
    assert transcripts, f"Claude Code {_version(claude)} wrote no transcript"
    text = "\n".join(t.read_text() for t in transcripts)
    assert "hook_additional_context" in text, "no hook_additional_context entry in the transcript"
    assert "HERON-5521" in text, "approved decision not injected"
    assert "OSPREY-0001" not in text, "pending decision must not be injected"
    log = (Path(os.environ["XDG_CACHE_HOME"]) / "decision-ledger" / "hook-log.jsonl").read_text()
    runs = [json.loads(l) for l in log.strip().splitlines()]
    start = [r for r in runs if r["source"] == "startup"]
    assert start and start[-1]["agent"] == "claude" and start[-1]["status"] == "ok" and start[-1]["count"] == 1
    # The SessionEnd capture hook ran too, and did nothing because capture is off for this project.
    assert any(r["source"] == "SessionEnd" and r["status"] == "capture-off" for r in runs)


def test_claude_code_session_end_adds_suggestions_when_capture_is_on(ledger_project, tmp_path):
    """Real Claude Code: a finished session's own words become a suggestion, never an approved decision."""
    import sqlite3
    import time
    claude = _find_claude()
    if not claude:
        pytest.skip("Claude Code CLI not found (set DL_CLAUDE_BIN)")
    proj, dbp = ledger_project
    con = sqlite3.connect(dbp)
    con.execute("UPDATE projects SET auto_capture=1 WHERE slug='real-check'")
    con.commit()
    integrations.install("claude", str(proj), "project")
    cfg = tmp_path / "claude-config"
    cfg.mkdir()
    env = {**os.environ, "CLAUDE_CONFIG_DIR": str(cfg)}
    env.pop("ANTHROPIC_API_KEY", None)
    prompt = "We decided to use PostgreSQL 16 for the main database from now on. Reply OK."
    subprocess.run([claude, "-p", prompt], cwd=proj, env=env, stdin=subprocess.DEVNULL,
                   capture_output=True, text=True, timeout=180)
    rows = []
    for _ in range(60):  # the worker runs in the background after the session ends
        rows = con.execute("SELECT text, status, origin FROM decisions WHERE text LIKE '%PostgreSQL 16%'").fetchall()
        if rows:
            break
        time.sleep(0.5)
    log = (Path(os.environ["XDG_CACHE_HOME"]) / "decision-ledger" / "hook-log.jsonl").read_text()
    assert rows, f"no suggestion from Claude Code {_version(claude)}; hook log:\n{log[-2000:]}"
    assert rows[0][1] == "suggested" and rows[0][2] == "import_heuristic"
    src = con.execute("SELECT kind, verification, label FROM decision_sources ORDER BY id DESC LIMIT 1").fetchone()
    assert src[0] == "claude_code" and src[1] == "verified"


@pytest.mark.skipif(os.environ.get("DL_REAL_CODEX") != "1",
                    reason="set DL_REAL_CODEX=1 to run (uses your Codex login and one model call)")
def test_codex_sessionstart_hook_answer_uses_approved(ledger_project):
    codex = _find_codex()
    if not codex:
        pytest.skip("Codex CLI not found (set DL_CODEX_BIN)")
    proj, _ = ledger_project
    cmd = integrations.hook_command("codex")
    hooks = ("hooks.SessionStart=[{hooks=[{type=\"command\",command='" + cmd.replace("'", "") +
             "',timeout=15,statusMessage=\"Loading approved decisions\"}]}]")
    r = subprocess.run([codex, "exec", "--skip-git-repo-check", "--ephemeral", "--dangerously-bypass-hook-trust",
                        "-c", hooks, "What is the release codename? Reply with the codename only."],
                       cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)
    out = r.stdout + r.stderr
    if "Not logged in" in out:
        pytest.skip("Codex is not logged in")
    assert "HERON-5521" in r.stdout, out[-2000:]
    assert "OSPREY-0001" not in r.stdout


@pytest.mark.skipif(os.environ.get("DL_REAL_CODEX") != "1",
                    reason="set DL_REAL_CODEX=1 to run (uses your Codex login)")
def test_codex_session_end_adds_suggestions_when_capture_is_on(ledger_project):
    """Real Codex: SessionEnd fires when `codex exec` finishes; its transcript becomes a suggestion.

    This run keeps a session file (SessionEnd needs one); the test deletes it afterwards.
    """
    import sqlite3
    import time
    codex = _find_codex()
    if not codex:
        pytest.skip("Codex CLI not found (set DL_CODEX_BIN)")
    proj, dbp = ledger_project
    con = sqlite3.connect(dbp)
    con.execute("UPDATE projects SET auto_capture=1 WHERE slug='real-check'")
    con.commit()
    cmd = integrations.hook_command("codex").replace(" hook ", " capture ").replace("'", "")
    hooks = "hooks.SessionEnd=[{hooks=[{type=\"command\",command='" + cmd + "',timeout=3}]}]"
    r = subprocess.run([codex, "exec", "--skip-git-repo-check", "--dangerously-bypass-hook-trust", "-c", hooks,
                        "We decided to use PostgreSQL 16 for the main database from now on. Reply OK only."],
                       cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)
    if "Not logged in" in r.stdout + r.stderr:
        pytest.skip("Codex is not logged in")
    rows = []
    for _ in range(40):
        rows = con.execute("SELECT status FROM decisions WHERE text LIKE '%PostgreSQL 16%'").fetchall()
        if rows:
            break
        time.sleep(0.5)
    src = con.execute("SELECT locator FROM decision_sources WHERE kind='codex' ORDER BY id DESC LIMIT 1").fetchone()
    if src:
        made = json.loads(src[0]).get("path", "")
        if made.startswith(os.path.expanduser("~/.codex/sessions/")) and str(proj) in Path(made).read_text()[:2000]:
            os.remove(made)
    assert rows and rows[0][0] == "suggested", (r.stdout + r.stderr)[-2000:]
