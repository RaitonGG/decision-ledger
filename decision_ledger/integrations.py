"""Claude Code and Codex integration through their documented SessionStart hooks.

Claude Code (https://code.claude.com/docs/en/hooks): SessionStart fires with source
startup|resume|clear|compact; hookSpecificOutput.additionalContext is added to context;
strings are capped at 10,000 characters.
Codex (https://developers.openai.com/codex/hooks): SessionStart fires with source
startup|resume|clear|compact|fork; additionalContext is added as developer context.
Project hooks in .codex/ load only for trusted projects.

The hook never blocks a session. If decisions cannot be loaded, it says so in the context.
Neither agent is guaranteed to follow the injected text.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import core
from .db import connect

LINK_FILE = ".decision-ledger.json"
MARK_START = "<!-- decision-ledger:start (generated; edit decisions in Decision Ledger, not here) -->"
MARK_END = "<!-- decision-ledger:end -->"


def cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(Path.home(), ".cache")
    p = Path(base) / "decision-ledger"
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    return p


def find_link(start: str) -> tuple[Path, dict] | None:
    p = Path(start).resolve()
    for d in [p, *p.parents]:
        f = d / LINK_FILE
        if f.is_file():
            try:
                return d, json.loads(f.read_text())
            except ValueError:
                return None
    return None


def write_link(root: str, project_slug: str, *, server: str | None = None, db: str | None = None) -> Path:
    data = {"project": project_slug}
    if server:
        data["server"] = server.rstrip("/")
    if db:
        data["db"] = db
    f = Path(root) / LINK_FILE
    f.write_text(json.dumps(data, indent=2) + "\n")
    return f


# ---------------------------------------------------------------- loading context

def load_context_text(cwd: str, *, cfg=None, limit: int = core.CONTEXT_CHAR_LIMIT) -> tuple[str | None, dict]:
    """Return (context_text or None if the directory is not linked, status dict)."""
    found = find_link(cwd)
    if not found:
        return None, {"status": "not-linked"}
    root, link = found
    slug = link.get("project")
    if not slug:
        return f"Decision Ledger: {root / LINK_FILE} has no project name; no decisions were loaded.", {"status": "bad-link"}
    if link.get("server"):
        return _remote_context(link["server"], slug, limit)
    db_path = link.get("db") or os.environ.get("DL_DB") or (cfg.db_path if cfg else None)
    if not db_path:
        from .config import default_db_path
        db_path = default_db_path()
    db_path = os.path.expanduser(db_path)
    if not os.path.isabs(db_path):
        db_path = str(root / db_path)
    if not os.path.exists(db_path):
        return (f"Decision Ledger: the ledger database {db_path} does not exist, so no approved decisions were loaded.",
                {"status": "no-db"})
    db = connect(db_path)
    try:
        actor = core.ensure_local(db) if not link.get("org") else None
        if actor is None:
            org = db.execute("SELECT id FROM orgs WHERE slug=?", (link["org"],)).fetchone()
            if not org:
                return f"Decision Ledger: organization {link['org']} not found.", {"status": "not-found"}
            p = db.execute("SELECT * FROM projects WHERE org_id=? AND slug=?", (org["id"], slug)).fetchone()
        else:
            p = db.execute("SELECT * FROM projects WHERE org_id=? AND slug=?", (actor.org_id, slug)).fetchone()
        if not p:
            return f"Decision Ledger: project \"{slug}\" was not found in {db_path}; no decisions were loaded.", {"status": "not-found"}
        owner = db.execute("SELECT user_id FROM memberships WHERE org_id=? AND role='owner' LIMIT 1", (p["org_id"],)).fetchone()
        reader = core.Actor(owner["user_id"], p["org_id"], "owner")
        payload = core.context_payload(db, reader, p)
    finally:
        db.close()
    return core.render_context(payload, limit=limit, footer_cmd=f"decision-ledger export --project {slug}"), \
        {"status": "ok", "count": len(payload["decisions"]), "source": "local"}


def _token_for(server: str) -> str | None:
    if os.environ.get("DECISION_LEDGER_TOKEN"):
        return os.environ["DECISION_LEDGER_TOKEN"]
    cred = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "decision-ledger" / "credentials.json"
    if cred.is_file():
        try:
            return json.loads(cred.read_text()).get(server.rstrip("/"))
        except ValueError:
            return None
    return None


def save_token(server: str, token: str) -> Path:
    d = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "decision-ledger"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    f = d / "credentials.json"
    data = json.loads(f.read_text()) if f.is_file() else {}
    data[server.rstrip("/")] = token
    f.write_text(json.dumps(data, indent=2))
    os.chmod(f, 0o600)
    return f


def fetch_remote_payload(server: str, slug: str, token: str, timeout: float = 4.0) -> dict:
    req = urllib.request.Request(f"{server.rstrip('/')}/api/v1/projects/{slug}/context",
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - URL comes from the user's link file
        return json.loads(r.read())


def _remote_context(server: str, slug: str, limit: int) -> tuple[str, dict]:
    token = _token_for(server)
    key = hashlib.sha256(f"{server}|{slug}".encode()).hexdigest()[:24]
    cache = cache_dir() / f"remote-{key}.json"
    if not token:
        return (f"Decision Ledger: no API token for {server}; approved decisions were not loaded. "
                "The user can run `decision-ledger login --server ...`."), {"status": "no-token"}
    try:
        payload = fetch_remote_payload(server, slug, token)
        cache.write_text(json.dumps(payload))
        os.chmod(cache, 0o600)
        note, status = "", {"status": "ok", "count": len(payload["decisions"]), "source": "server"}
    except (urllib.error.URLError, OSError, ValueError) as e:
        if not cache.is_file():
            return (f"Decision Ledger: the server {server} could not be reached ({e.__class__.__name__}) and there is no "
                    "cached copy; approved decisions were not loaded."), {"status": "unreachable"}
        payload = json.loads(cache.read_text())
        age = time.strftime("%Y-%m-%d %H:%M", time.gmtime(cache.stat().st_mtime))
        note = f"(Server unreachable; this is the cached copy from {age} UTC and may be out of date.)\n"
        status = {"status": "cached", "count": len(payload["decisions"]), "source": "cache"}
    return note + core.render_context(payload, limit=limit - len(note)), status


# ---------------------------------------------------------------- hook entry point

def run_hook(agent: str, stdin_text: str, *, cfg=None) -> str:
    """Return the JSON a SessionStart hook prints. Never raises."""
    try:
        event = json.loads(stdin_text) if stdin_text.strip() else {}
    except ValueError:
        event = {}
    cwd = event.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    source = event.get("source", "")
    try:
        text, status = load_context_text(cwd, cfg=cfg)
    except Exception as e:  # never break the agent session
        text, status = (f"Decision Ledger: approved decisions could not be loaded ({e.__class__.__name__}).",
                        {"status": "error", "error": e.__class__.__name__})
    _log_hook(agent, source, cwd, {("via" if k == "source" else k): v for k, v in status.items()})
    if text is None:
        return ""
    return json.dumps({"hookSpecificOutput": {"hookEventName": event.get("hook_event_name") or "SessionStart",
                                              "additionalContext": text}})


def _log_hook(agent, source, cwd, status):
    try:
        with open(cache_dir() / "hook-log.jsonl", "a") as f:
            f.write(json.dumps({"at": int(time.time()), "agent": agent, "source": source, "cwd": cwd, **status}) + "\n")
    except OSError:
        pass


def last_hook_runs(n: int = 10) -> list[dict]:
    f = cache_dir() / "hook-log.jsonl"
    if not f.is_file():
        return []
    return [json.loads(l) for l in f.read_text().splitlines()[-n:] if l.strip()]


# ---------------------------------------------------------------- installers

def hook_command(agent: str) -> str:
    """Shell command for the hook, pinned to this Python interpreter and this package."""
    pkg_parent = str(Path(__file__).resolve().parent.parent)
    importable = any(os.path.abspath(p) == pkg_parent for p in sys.path if p) and "site-packages" in pkg_parent
    py = sys.executable
    base = f'"{py}" -m decision_ledger hook {agent}'
    return base if importable else f'PYTHONPATH="{pkg_parent}" {base}'


def _is_ours(group: dict) -> bool:
    return any("decision_ledger hook" in (h.get("command") or "") for h in group.get("hooks", []))


def _merge_session_start(config: dict, agent: str) -> dict:
    hooks = config.setdefault("hooks", {})
    groups = [g for g in hooks.get("SessionStart", []) if not _is_ours(g)]
    # No matcher: runs for every source (startup, resume, clear, compact; fork on Codex).
    groups.append({"hooks": [{"type": "command", "command": hook_command(agent), "timeout": 15,
                              **({"statusMessage": "Loading approved decisions", "additionalContextLimit": 4000} if agent == "codex" else {})}]})
    hooks["SessionStart"] = groups
    return config


def _remove_ours(config: dict) -> dict:
    hooks = config.get("hooks", {})
    if "SessionStart" in hooks:
        hooks["SessionStart"] = [g for g in hooks["SessionStart"] if not _is_ours(g)]
        if not hooks["SessionStart"]:
            del hooks["SessionStart"]
    if not hooks and "hooks" in config:
        del config["hooks"]
    return config


def _rewrite_json(path: Path, fn) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(path.read_text()) if path.is_file() and path.read_text().strip() else {}
    if path.is_file():
        (path.parent / (path.name + ".bak")).write_text(path.read_text())
    path.write_text(json.dumps(fn(data), indent=2) + "\n")
    return path


def claude_settings_path(root: str, scope: str) -> Path:
    if scope == "user":
        return Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude")) / "settings.json"
    return Path(root) / ".claude" / ("settings.local.json" if scope == "local" else "settings.json")


def codex_hooks_path(root: str, scope: str) -> Path:
    if scope == "user":
        return Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "hooks.json"
    return Path(root) / ".codex" / "hooks.json"


def install(agent: str, root: str, scope: str) -> Path:
    if agent == "claude":
        return _rewrite_json(claude_settings_path(root, scope), lambda c: _merge_session_start(c, "claude"))
    if agent == "codex":
        return _rewrite_json(codex_hooks_path(root, scope), lambda c: _merge_session_start(c, "codex"))
    raise ValueError(agent)


def uninstall(agent: str, root: str, scope: str) -> Path:
    path = claude_settings_path(root, scope) if agent == "claude" else codex_hooks_path(root, scope)
    if path.is_file():
        _rewrite_json(path, _remove_ours)
    return path


# ---------------------------------------------------------------- manual fallback: managed block in AGENTS.md / CLAUDE.md

def write_managed_block(path: str, text: str) -> Path:
    p = Path(path)
    body = f"{MARK_START}\n## Approved project decisions\n\n{text.strip()}\n{MARK_END}\n"
    old = p.read_text() if p.is_file() else ""
    if MARK_START.split(" (")[0] in old:
        new = re.sub(re.escape(MARK_START.split(" (")[0]) + r".*?" + re.escape(MARK_END) + r"\n?", lambda m: body, old, flags=re.S)
    else:
        new = (old.rstrip() + "\n\n" if old.strip() else "") + body
    p.write_text(new)
    return p
