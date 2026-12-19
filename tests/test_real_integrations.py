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
    last = json.loads(log.strip().splitlines()[-1])
    assert last["agent"] == "claude" and last["source"] == "startup" and last["status"] == "ok" and last["count"] == 1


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
