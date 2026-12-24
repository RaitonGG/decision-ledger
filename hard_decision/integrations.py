"""Claude Code and Codex integration through their documented SessionStart hooks.

Claude Code (https://code.claude.com/docs/en/hooks): SessionStart fires with source
startup|resume|clear|compact; hookSpecificOutput.additionalContext is added to context;
strings are capped at 10,000 characters.
Codex (https://developers.openai.com/codex/hooks): SessionStart fires with source
startup|resume|clear|compact|fork; additionalContext is added as developer context.
Project hooks in .codex/ load only for trusted projects.

The hook never blocks a session. If decisions cannot be loaded, it says so in the context.
Neither agent is guaranteed to follow the injected text.

Capture (optional, per project): both agents also document SessionEnd and PreCompact hooks
whose input includes transcript_path. When a project has auto_capture switched on, the
capture hook starts a background worker that scans that transcript for candidate
decisions and adds them as suggestions. SessionEnd hooks get about one second, so the hook
itself only checks the switch and starts the worker. Nothing is sent anywhere.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import core
from .db import connect

LINK_FILE = ".hard-decision.json"
LEGACY_LINK_FILE = ".decision-ledger.json"  # written before the project was renamed; still read
MARK_START = "<!-- hard-decision:start (generated; edit decisions in Hard Decision, not here) -->"
MARK_END = "<!-- hard-decision:end -->"
LEGACY_MARKS = ("<!-- decision-ledger:start", "<!-- decision-ledger:end -->")


def app_dir(base: str | Path) -> Path:
    """base/hard-decision, or base/decision-ledger when only that one exists (from before the rename)."""
    new, old = Path(base) / "hard-decision", Path(base) / "decision-ledger"
    return old if old.is_dir() and not new.exists() else new


def config_dir() -> Path:
    return app_dir(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def cache_dir() -> Path:
    p = app_dir(os.environ.get("XDG_CACHE_HOME") or os.path.join(Path.home(), ".cache"))
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    return p


def find_link(start: str) -> tuple[Path, dict] | None:
    p = Path(start).resolve()
    for d in [p, *p.parents]:
        for name in (LINK_FILE, LEGACY_LINK_FILE):
            f = d / name
            if f.is_file():
                try:
                    return d, json.loads(f.read_text())
                except ValueError:
                    return None
    return None


def write_link(root: str, project_slug: str, *, server: str | None = None, db: str | None = None,
               capture: bool | None = None) -> Path:
    data = {"project": project_slug}
    if server:
        data["server"] = server.rstrip("/")
    if capture is not None:
        data["capture"] = bool(capture)
    if db:
        data["db"] = db
    f = Path(root) / LINK_FILE
    f.write_text(json.dumps(data, indent=2) + "\n")
    (Path(root) / LEGACY_LINK_FILE).unlink(missing_ok=True)  # replaced by the file just written
    return f


# ---------------------------------------------------------------- loading context

def _link_db_path(root: Path, link: dict, cfg=None) -> str:
    db_path = link.get("db") or os.environ.get("DL_DB") or (cfg.db_path if cfg else None)
    if not db_path:
        from .config import default_db_path
        db_path = default_db_path()
    db_path = os.path.expanduser(db_path)
    if not os.path.isabs(db_path):
        db_path = str(root / db_path)
    return db_path


def _linked_project(db, link: dict):
    """The linked project row, read as its organization owner (local ledgers only)."""
    if link.get("org"):
        org = db.execute("SELECT id FROM orgs WHERE slug=?", (link["org"],)).fetchone()
        org_id = org["id"] if org else None
    else:
        org_id = core.ensure_local(db).org_id
    if org_id is None:
        return None, None
    p = db.execute("SELECT * FROM projects WHERE org_id=? AND slug=?", (org_id, link.get("project"))).fetchone()
    owner = db.execute("SELECT user_id FROM memberships WHERE org_id=? AND role='owner' LIMIT 1", (org_id,)).fetchone()
    return p, (core.Actor(owner["user_id"], org_id, "owner") if owner else None)

def load_context_text(cwd: str, *, cfg=None, limit: int = core.CONTEXT_CHAR_LIMIT) -> tuple[str | None, dict]:
    """Return (context_text or None if the directory is not linked, status dict)."""
    found = find_link(cwd)
    if not found:
        return None, {"status": "not-linked"}
    root, link = found
    slug = link.get("project")
    if not slug:
        return f"Hard Decision: {root / LINK_FILE} has no project name; no decisions were loaded.", {"status": "bad-link"}
    if link.get("server"):
        return _remote_context(link["server"], slug, limit)
    db_path = _link_db_path(root, link, cfg)
    if not os.path.exists(db_path):
        return (f"Hard Decision: the ledger database {db_path} does not exist, so no approved decisions were loaded.",
                {"status": "no-db"})
    db = connect(db_path)
    try:
        actor = core.ensure_local(db) if not link.get("org") else None
        if actor is None:
            org = db.execute("SELECT id FROM orgs WHERE slug=?", (link["org"],)).fetchone()
            if not org:
                return f"Hard Decision: organization {link['org']} not found.", {"status": "not-found"}
            p = db.execute("SELECT * FROM projects WHERE org_id=? AND slug=?", (org["id"], slug)).fetchone()
        else:
            p = db.execute("SELECT * FROM projects WHERE org_id=? AND slug=?", (actor.org_id, slug)).fetchone()
        if not p:
            return f"Hard Decision: project \"{slug}\" was not found in {db_path}; no decisions were loaded.", {"status": "not-found"}
        owner = db.execute("SELECT user_id FROM memberships WHERE org_id=? AND role='owner' LIMIT 1", (p["org_id"],)).fetchone()
        reader = core.Actor(owner["user_id"], p["org_id"], "owner")
        payload = core.context_payload(db, reader, p)
    finally:
        db.close()
    return core.render_context(payload, limit=limit, footer_cmd=f"hard-decision export --project {slug}"), \
        {"status": "ok", "count": len(payload["decisions"]), "source": "local"}


def env_token() -> str | None:
    return os.environ.get("HARD_DECISION_TOKEN") or os.environ.get("DECISION_LEDGER_TOKEN") or None


def _token_for(server: str, slug: str | None = None) -> str | None:
    """A token saved for this project on this server, else one saved for the whole server."""
    env = env_token()
    if env:
        return env
    cred = config_dir() / "credentials.json"
    if cred.is_file():
        try:
            data = json.loads(cred.read_text())
        except ValueError:
            return None
        server = server.rstrip("/")
        return (data.get(f"{server}#{slug}") if slug else None) or data.get(server)
    return None


def save_token(server: str, token: str, slug: str | None = None) -> Path:
    d = config_dir()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    f = d / "credentials.json"
    data = json.loads(f.read_text()) if f.is_file() else {}
    data[server.rstrip("/") + (f"#{slug}" if slug else "")] = token
    f.write_text(json.dumps(data, indent=2))
    os.chmod(f, 0o600)
    return f


def fetch_remote_payload(server: str, slug: str, token: str, timeout: float = 4.0) -> dict:
    req = urllib.request.Request(f"{server.rstrip('/')}/api/v1/projects/{slug}/context",
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - URL comes from the user's link file
        return json.loads(r.read())


def api_call(server: str, path: str, token: str, body: dict | None = None, timeout: float = 15.0) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"{server.rstrip('/')}{path}", data=data, method="POST" if data else "GET",
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/json",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - URL comes from the user's link file
        return json.loads(r.read() or b"{}")


def _remote_context(server: str, slug: str, limit: int) -> tuple[str, dict]:
    token = _token_for(server, slug)
    key = hashlib.sha256(f"{server}|{slug}".encode()).hexdigest()[:24]
    cache = cache_dir() / f"remote-{key}.json"
    if not token:
        return (f"Hard Decision: no API token for {server}; approved decisions were not loaded. "
                "The user can run `hard-decision connect` with the project address shown on its Connect page."), {"status": "no-token"}
    try:
        payload = fetch_remote_payload(server, slug, token)
        cache.write_text(json.dumps(payload))
        os.chmod(cache, 0o600)
        note, status = "", {"status": "ok", "count": len(payload["decisions"]), "source": "server"}
    except (urllib.error.URLError, OSError, ValueError) as e:
        if not cache.is_file():
            return (f"Hard Decision: the server {server} could not be reached ({e.__class__.__name__}) and there is no "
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
        from . import guard
        note = guard.context_note(cwd, cfg=cfg)  # the enforced rules and the names of the vault's values
        text, status = load_context_text(cwd, cfg=cfg, limit=core.CONTEXT_CHAR_LIMIT - len(note) - 2)
        if text is not None and note:
            text = text.rstrip() + "\n\n" + note
    except Exception as e:  # never break the agent session
        text, status = (f"Hard Decision: approved decisions could not be loaded ({e.__class__.__name__}).",
                        {"status": "error", "error": e.__class__.__name__})
    _log_hook(agent, source, cwd, {("via" if k == "source" else k): v for k, v in status.items()})
    if text is None:
        return ""
    return json.dumps({"hookSpecificOutput": {"hookEventName": event.get("hook_event_name") or "SessionStart",
                                              "additionalContext": text}})


# ---------------------------------------------------------------- capture: suggestions from finished sessions

MAX_CAPTURE_BYTES = 1024 * 1024 * 1024  # local transcripts of long sessions are often 100 MB or more


def run_capture(agent: str, stdin_text: str, *, cfg=None, spawn=None) -> dict:
    """SessionEnd / PreCompact hook. Starts a background scan if the linked project allows it. Never raises, prints nothing."""
    try:
        event = json.loads(stdin_text) if stdin_text.strip() else {}
    except ValueError:
        event = {}
    cwd = event.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    when = event.get("hook_event_name") or "capture"
    status = _capture_status(event, cwd, cfg)
    if status.get("status") == "starting":
        try:
            (spawn or _spawn_worker)(status.pop("argv"))
            status["status"] = "started"
        except Exception as e:  # never break the agent
            status = {"status": "error", "error": e.__class__.__name__}
    _log_hook(agent, when, cwd, status)
    return status


def _capture_status(event: dict, cwd: str, cfg) -> dict:
    try:
        found = find_link(cwd)
        if not found:
            return {"status": "not-linked"}
        root, link = found
        transcript = event.get("transcript_path") or ""
        if link.get("server"):
            # Team server: the worker asks the server whether the project wants suggestions, scans the transcript
            # on this computer, and sends only the redacted candidate sentences.
            if link.get("capture") is False:
                return {"status": "capture-off"}
            if not transcript or not os.path.isfile(transcript):
                return {"status": "no-transcript"}
            if not link.get("project") or not _token_for(link["server"], link.get("project")):
                return {"status": "no-token"}
            return {"status": "starting", "argv": [sys.executable, "-m", "hard_decision", "capture-worker",
                                                   "--slug", link["project"], "--server", link["server"],
                                                   "--transcript", os.path.abspath(transcript)]}
        if not transcript or not os.path.isfile(transcript):
            return {"status": "no-transcript"}
        db_path = _link_db_path(root, link, cfg)
        if not os.path.exists(db_path):
            return {"status": "no-db"}
        db = connect(db_path)
        try:
            p, _ = _linked_project(db, link)
        finally:
            db.close()
        if not p:
            return {"status": "not-found"}
        if not p["auto_capture"] or p["archived_at"]:
            return {"status": "capture-off"}
        argv = [sys.executable, "-m", "hard_decision", "--db", db_path, "capture-worker",
                "--slug", p["slug"], "--org-slug", link.get("org") or "", "--transcript", os.path.abspath(transcript)]
        return {"status": "starting", "argv": argv}
    except Exception as e:
        return {"status": "error", "error": e.__class__.__name__}


def _spawn_worker(argv: list[str]) -> None:
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "close_fds": True}
    if os.name == "nt":
        kw["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    subprocess.Popen(argv, **kw)  # noqa: S603 - fixed argv built above


def capture_transcript(db_path: str, project_slug: str, transcript: str, *, org: str = "", cfg=None) -> dict:
    """Scan one agent transcript into suggestions for a project that has auto_capture on."""
    from . import importers
    path = Path(transcript)
    if not path.is_file():
        return {"status": "no-transcript"}
    if path.stat().st_size > MAX_CAPTURE_BYTES:
        return {"status": "too-large"}
    db = connect(db_path)
    try:
        p, actor = _linked_project(db, {"project": project_slug, "org": org or None})
        if not p or not actor:
            return {"status": "not-found"}
        if not p["auto_capture"] or p["archived_at"]:
            return {"status": "capture-off"}
        data = path.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        if db.execute("SELECT 1 FROM imports WHERE project_id=? AND file_sha256=?", (p["id"], sha)).fetchone():
            return {"status": "unchanged"}
        r = importers.import_transcript(db, actor, p, data, filename=path.name, local_path=str(path), cfg=cfg,
                                        max_bytes=MAX_CAPTURE_BYTES)
        return {"status": "ok", "created": len(r["created"]), "messages": r["messages"]}
    finally:
        db.close()


def capture_remote(server: str, project_slug: str, transcript: str, *, call=None) -> dict:
    """Capture for a folder linked to a team server. The transcript is read here and stays here."""
    from . import importers
    call = call or api_call
    path = Path(transcript)
    if not path.is_file():
        return {"status": "no-transcript"}
    if path.stat().st_size > MAX_CAPTURE_BYTES:
        return {"status": "too-large"}
    token = _token_for(server, project_slug)
    if not token:
        return {"status": "no-token"}
    try:
        state = call(server, f"/api/v1/projects/{project_slug}/capture", token)
        if not state.get("enabled"):
            return {"status": "capture-off"}
        if not state.get("can_submit"):
            return {"status": "token-read-only"}
        data = path.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        seen_file = cache_dir() / f"captured-{hashlib.sha256(f'{server}|{project_slug}'.encode()).hexdigest()[:24]}.json"
        seen = json.loads(seen_file.read_text()) if seen_file.is_file() else []
        if sha in seen:
            return {"status": "unchanged"}
        scan = importers.scan_for_server(data, filename=path.name)
        created = 0
        if scan["candidates"]:  # nothing is sent for a session with no candidate decisions
            created = call(server, f"/api/v1/projects/{project_slug}/suggestions", token, scan).get("created", 0)
        seen_file.write_text(json.dumps((seen + [sha])[-500:]))
        return {"status": "ok", "created": created, "messages": scan["messages"], "via": "server"}
    except urllib.error.HTTPError as e:
        return {"status": "server-refused", "code": e.code}
    except (urllib.error.URLError, OSError, ValueError) as e:
        return {"status": "unreachable", "error": e.__class__.__name__}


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
    base = f'"{py}" -m hard_decision hook {agent}'
    return base if importable else f'PYTHONPATH="{pkg_parent}" {base}'


OUR_EVENTS = ("SessionStart", "SessionEnd", "PreCompact", "PreToolUse", "Stop")
# Claude Code's own file rules, as a second layer under the guard hook: they also cover searches and some shell reads.
CLAUDE_DENY = ("Read(./.env)", "Read(./.env.local)", "Read(./.env.*.local)", "Read(./.env.development)",
               "Read(./.env.production)", "Read(./.env.staging)", "Read(./.env.test)")


def _is_ours(group: dict) -> bool:
    return any(re.search(r"(hard_decision|decision_ledger) (hook|capture|guard)\b", h.get("command") or "") for h in group.get("hooks", []))


def _merge_session_start(config: dict, agent: str) -> dict:
    hooks = config.setdefault("hooks", {})
    capture = hook_command(agent).replace(" hook ", " capture ")
    guard = hook_command(agent).replace(" hook ", " guard ")
    wanted = {
        # No matcher: runs for every source (startup, resume, clear, compact; fork on Codex).
        "SessionStart": {"type": "command", "command": hook_command(agent), "timeout": 15,
                         **({"statusMessage": "Loading approved decisions", "additionalContextLimit": 4000} if agent == "codex" else {})},
        # Both only start a background worker, and only for projects with capture switched on.
        "SessionEnd": {"type": "command", "command": capture, "timeout": 3},
        "PreCompact": {"type": "command", "command": capture, "timeout": 10},
        # The hard rules (guard.py). No matcher: every tool call is checked. On Claude Code a hook that crashes
        # or times out would let the call through unless onFailure says otherwise.
        "PreToolUse": {"type": "command", "command": guard, "timeout": 20,
                       **({"onFailure": "block"} if agent == "claude" else {})},
        # Runs the project's must-pass commands, so it needs as long as a test run takes.
        "Stop": {"type": "command", "command": guard, "timeout": 1800},
    }
    for event, hook in wanted.items():
        groups = [g for g in hooks.get(event, []) if not _is_ours(g)]
        groups.append({"hooks": [hook]})
        hooks[event] = groups
    if agent == "claude":
        deny = config.setdefault("permissions", {}).setdefault("deny", [])
        deny += [r for r in CLAUDE_DENY if r not in deny]
    return config


def _remove_ours(config: dict) -> dict:
    hooks = config.get("hooks", {})
    for event in OUR_EVENTS:
        if event in hooks:
            hooks[event] = [g for g in hooks[event] if not _is_ours(g)]
            if not hooks[event]:
                del hooks[event]
    if not hooks and "hooks" in config:
        del config["hooks"]
    perms = config.get("permissions")
    if isinstance(perms, dict) and isinstance(perms.get("deny"), list):
        perms["deny"] = [r for r in perms["deny"] if r not in CLAUDE_DENY]
        if not perms["deny"]:
            del perms["deny"]
        if not perms:
            del config["permissions"]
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
    for start, end in ((MARK_START.split(" (")[0], MARK_END), LEGACY_MARKS):
        if start in old:
            new = re.sub(re.escape(start) + r".*?" + re.escape(end) + r"\n?", lambda m: body, old, count=1, flags=re.S)
            break
    else:
        new = (old.rstrip() + "\n\n" if old.strip() else "") + body
    p.write_text(new)
    return p
