"""Hard rules: checks that code runs on an agent's actions, instead of text the agent is asked to follow.

Both Claude Code and Codex document a PreToolUse hook that can refuse a tool call and a Stop hook that can
refuse to let the agent finish (https://code.claude.com/docs/en/hooks, https://developers.openai.com/codex/hooks).
`hard-decision guard <agent>` is that hook. A project's rules are one of four kinds:

  no-command  a regular expression; a shell command that matches is refused
  no-read     a file pattern; the agent may not read or change those files
  no-edit     a file pattern; the agent may read those files but not change them
  must-pass   a shell command; the agent may not finish its turn while it fails (tests, a linter)

Some protections are always on in a linked folder: .env files and the vault cannot be read, the hook settings
and the ledger cannot be changed, and the commands that manage rules and reveal vault values are refused.

How firm each check is:
- File tools (Read, Edit, Write, apply_patch) name the file, so those checks are exact.
- Shell commands are checked by reading the command text: the files it names, after expanding ~ and wildcards.
  A command that builds a file name at run time, or changes files without naming them (`git checkout .`), is
  not caught. Claude Code's own `permissions.deny` and sandbox settings are a second layer for that.
- If the rules cannot be loaded, tool calls are refused rather than let through.
"""
from __future__ import annotations

import glob as globlib
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

from . import core, integrations, vault
from .db import connect, now

KINDS = ("no-command", "no-read", "no-edit", "must-pass")
KIND_HELP = {
    "no-command": "shell commands matching this regular expression are refused",
    "no-read": "these files cannot be read or changed",
    "no-edit": "these files cannot be changed",
    "must-pass": "this command must succeed before the agent may finish",
}
MAX_STOP_BLOCKS = 3          # after this many failed attempts in a row the agent may stop, and the person is told
CHECK_TIMEOUT = 600          # seconds one must-pass command may run
AGENT_ENV = ("CLAUDECODE", "CLAUDE_CODE_CHILD_SESSION", "AI_AGENT", "CODEX_SANDBOX", "CODEX_THREAD_ID",
             "CODEX_SANDBOX_NETWORK_DISABLED")

# The commands only a person may run. An agent that could switch a rule off would not be bound by it.
_PROGRAM = r"(?:hard[-_]decision|decision[-_]ledger|ledger\.py)"
MANAGE_RX = _PROGRAM + r"\b[^\n]*?\b(?:rule\s+(?:add|rm|remove|delete|on|off)|vault\s+(?:show|set|rm|remove|delete)|uninstall)\b"

SHELL_TOOLS = {"bash", "shell", "exec_command", "local_shell", "powershell", "monitor", "unified_exec"}
READ_TOOLS = {"read", "grep", "notebookread"}
WRITE_TOOLS = {"edit", "write", "multiedit", "notebookedit"}
# First words of shell commands that only read. A command naming a no-edit file must be made of these.
READ_ONLY = {"cat", "head", "tail", "less", "more", "bat", "grep", "egrep", "fgrep", "rg", "ag", "ls", "ll", "tree",
             "wc", "diff", "cmp", "stat", "file", "sort", "uniq", "cut", "jq", "yq", "md5", "md5sum", "shasum",
             "sha256sum", "nl", "od", "xxd", "hexdump", "strings", "echo", "printf", "test", "[", "cd", "pwd", "true",
             "du", "basename", "dirname", "realpath", "readlink", "column", "tac", "which", "type"}
GIT_READ_ONLY = {"diff", "log", "show", "status", "blame", "grep", "ls-files", "cat-file", "rev-parse", "shortlog"}


@dataclass(frozen=True)
class Rule:
    id: int | None            # None for the built-in protections
    kind: str
    pattern: str
    reason: str = ""
    decision_id: int | None = None
    decision_text: str = ""
    enabled: bool = True

    @property
    def label(self) -> str:
        return f"rule #{self.id}" if self.id else "a built-in protection"


@dataclass(frozen=True)
class Verdict:
    rule: Rule
    message: str


# ---------------------------------------------------------------- storing rules

def add_rule(db, actor: core.Actor, project, kind: str, pattern: str, *, reason: str = "",
             decision_id: int | None = None) -> int:
    core.require(db, actor, project, "manage")
    pattern, reason = (pattern or "").strip(), " ".join((reason or "").split())
    if kind not in KINDS:
        raise core.Invalid(f"A rule is one of: {', '.join(KINDS)}.")
    if not pattern:
        raise core.Invalid("The rule needs a pattern (or, for must-pass, a command).")
    if len(pattern) > 2000 or len(reason) > 500:
        raise core.Invalid("That is too long for a rule.")
    if kind == "no-command":
        try:
            re.compile(pattern)
        except re.error as e:
            raise core.Invalid(f"Not a valid regular expression: {e}.") from None
    if decision_id is not None and not db.execute("SELECT 1 FROM decisions WHERE id=? AND project_id=?",
                                                  (decision_id, project["id"])).fetchone():
        raise core.NotFound(f"Decision {decision_id} is not in this project.")
    with core.tx(db):
        cur = db.execute("INSERT INTO rules(project_id,kind,pattern,reason,decision_id,created_by,created_at) "
                         "VALUES (?,?,?,?,?,?,?)", (project["id"], kind, pattern, reason, decision_id, actor.user_id, now()))
        core.audit(db, actor, "rule.add", "rule", cur.lastrowid, kind=kind, pattern=pattern)
    return cur.lastrowid


def _row_rule(r) -> Rule:
    return Rule(r["id"], r["kind"], r["pattern"], r["reason"], r["decision_id"], r["decision_text"] or "", bool(r["enabled"]))


def project_rules(db, project_id: int, *, enabled_only: bool = False) -> list[Rule]:
    rows = db.execute("SELECT r.*, d.text decision_text FROM rules r LEFT JOIN decisions d ON d.id=r.decision_id "
                      "WHERE r.project_id=?" + (" AND r.enabled=1" if enabled_only else "") + " ORDER BY r.id",
                      (project_id,)).fetchall()
    return [_row_rule(r) for r in rows]


def list_rules(db, actor: core.Actor, project) -> list[Rule]:
    core.require(db, actor, project, "read")
    return project_rules(db, project["id"])


def _own_rule(db, actor, project, rule_id: int):
    core.require(db, actor, project, "manage")
    if not db.execute("SELECT 1 FROM rules WHERE id=? AND project_id=?", (rule_id, project["id"])).fetchone():
        raise core.NotFound(f"Rule {rule_id} is not in this project.")


def set_enabled(db, actor: core.Actor, project, rule_id: int, enabled: bool) -> None:
    _own_rule(db, actor, project, rule_id)
    with core.tx(db):
        db.execute("UPDATE rules SET enabled=? WHERE id=?", (1 if enabled else 0, rule_id))
        core.audit(db, actor, "rule.on" if enabled else "rule.off", "rule", rule_id)


def remove_rule(db, actor: core.Actor, project, rule_id: int) -> None:
    _own_rule(db, actor, project, rule_id)
    with core.tx(db):
        db.execute("DELETE FROM rules WHERE id=?", (rule_id,))
        core.audit(db, actor, "rule.remove", "rule", rule_id)


# ---------------------------------------------------------------- the rules that apply in a folder

@dataclass
class Scope:
    root: str                     # the linked folder
    rules: list[Rule]
    protected_read: list[str]     # absolute paths that are always unreadable (vault, saved tokens)
    protected_edit: list[str]     # absolute paths that can never be changed (hook settings, the ledger)
    note: str = ""                # why project rules are missing, when they are


def load_scope(cwd: str, *, cfg=None) -> Scope | None:
    """The rules for the linked folder that contains cwd; None when the folder is not linked."""
    found = integrations.find_link(cwd)
    if not found:
        return None
    root, link = found
    rootp = os.path.realpath(root)
    cfgdir = integrations.config_dir()
    protected_read = [str(vault.store_path()), str(cfgdir / "credentials.json")]
    protected_edit = [os.path.join(rootp, integrations.LINK_FILE), os.path.join(rootp, integrations.LEGACY_LINK_FILE)]
    for scope in ("local", "project", "user"):
        protected_edit.append(str(integrations.claude_settings_path(rootp, scope)))
    for scope in ("project", "user"):
        protected_edit.append(str(integrations.codex_hooks_path(rootp, scope)))
    rules, note = [], ""
    if link.get("server"):
        note = "This folder is linked to a team server; project rules are kept in local ledgers only for now."
    else:
        db_path = integrations._link_db_path(Path(root), link, cfg)
        protected_edit += [db_path, db_path + "-wal", db_path + "-shm"]
        if os.path.exists(db_path):
            db = connect(db_path)
            try:
                p, _ = integrations._linked_project(db, link)
                if p and not p["archived_at"]:
                    rules = project_rules(db, p["id"], enabled_only=True)
            finally:
                db.close()
    return Scope(rootp, rules, [os.path.realpath(p) for p in protected_read], [os.path.realpath(p) for p in protected_edit], note)


# ---------------------------------------------------------------- matching files

def _glob_rx(pattern: str) -> re.Pattern:
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?"); i += 3
        elif pattern.startswith("**", i):
            out.append(".*"); i += 2
        elif pattern[i] == "*":
            out.append("[^/]*"); i += 1
        elif pattern[i] == "?":
            out.append("[^/]"); i += 1
        else:
            out.append(re.escape(pattern[i])); i += 1
    return re.compile("".join(out) + r"(?:/.*)?\Z")


def pattern_matches(pattern: str, path: str, root: str) -> bool:
    """gitignore-like: a pattern without / matches a file or folder name anywhere; with /, a path from the project folder."""
    pat = os.path.expanduser(pattern.strip())
    if os.path.isabs(pat):
        target = os.path.realpath(pat)
        return path == target or path.startswith(target.rstrip(os.sep) + os.sep) or fnmatchcase(path, pat)
    while pat.startswith("./"):
        pat = pat[2:]
    pat = pat.strip("/")
    if not pat:
        return False
    inside = path == root or path.startswith(root.rstrip(os.sep) + os.sep)
    rel = os.path.relpath(path, root).replace(os.sep, "/") if inside else None
    if "/" not in pat:
        parts = rel.split("/") if rel else [os.path.basename(path)]
        return any(fnmatchcase(part, pat) for part in parts)
    return bool(rel) and bool(_glob_rx(pat).match(rel))


def _resolved(path: str, cwd: str) -> list[str]:
    """The path as written and with symlinks followed: a link to a protected file is protected too."""
    p = os.path.expanduser(path)
    p = p if os.path.isabs(p) else os.path.join(cwd, p)
    return list(dict.fromkeys([os.path.normpath(p), os.path.realpath(p)]))


def _under(path: str, target: str) -> bool:
    return path == target or path.startswith(target.rstrip(os.sep) + os.sep)


def check_path(scope: Scope, path: str, cwd: str, *, write: bool) -> Verdict | None:
    for p in _resolved(path, cwd):
        name = os.path.basename(p)
        if vault.is_secret_env_name(name):
            return Verdict(Rule(None, "no-read", name), _secret_message(name))
        if any(_under(p, t) for t in scope.protected_read):
            return Verdict(Rule(None, "no-read", name), "Hard Decision blocked this: that file holds vault values or saved "
                           "access tokens, which agents cannot read. To use a value, run a command through "
                           f"`{cli_name()} vault run -- <command>`.")
        if write and any(p == t for t in scope.protected_edit):
            return Verdict(Rule(None, "no-edit", name), f"Hard Decision blocked this: {name} holds the project's enforced "
                           "rules or the hooks that check them, so only a person can change it. Tell the person what "
                           "you wanted to change and why.")
        for r in scope.rules:
            if r.kind == "no-read" or (write and r.kind == "no-edit"):
                if pattern_matches(r.pattern, p, scope.root):
                    return Verdict(r, _rule_message(r, f"{'changing' if write and r.kind == 'no-edit' else 'opening'} {path}"))
    return None


# ---------------------------------------------------------------- reading shell commands

_ENV_WORD = re.compile(r"(?<![\w.\-])\.env(?:\.[\w.\-]+)?(?![\w\-])")
_VAR = re.compile(r"\$\{?(HOME|PWD|CLAUDE_PROJECT_DIR)\}?")


def _plain(command: str) -> str:
    """The command with quoting removed, so `.e""nv` and `.e\\nv` read as `.env`."""
    return re.sub(r"[\"'\\`]", "", command)


def _words(command: str) -> list[str]:
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ""
        return list(lex)
    except ValueError:  # unbalanced quotes
        return [w for w in re.split(r"[\s;|&<>()\"'`]+", command) if w]


def shell_paths(command: str, cwd: str, root: str) -> list[str]:
    """Every file a command names, as far as its text shows: words, parts of words, and what wildcards expand to."""
    home = os.path.expanduser("~")
    env = {"HOME": home, "PWD": cwd, "CLAUDE_PROJECT_DIR": root}
    out: dict[str, None] = {}
    for word in _words(command):
        word = _VAR.sub(lambda m: env[m.group(1)], word)
        pieces = {word, *re.split(r"[=,:@{}<>()\[\]]+", word)}
        for piece in pieces:
            piece = piece.strip()
            if not piece or piece.startswith("-") and "/" not in piece and "." not in piece:
                continue
            if len(piece) > 1024:
                continue
            out[piece] = None
            if any(c in piece for c in "*?["):
                base = os.path.expanduser(piece)
                try:
                    hits = globlib.glob(base if os.path.isabs(base) else os.path.join(cwd, base), recursive=True)
                except (OSError, re.error, ValueError):
                    hits = []
                for h in hits[:500]:
                    out[h] = None
    return list(out)


def shell_read_only(command: str) -> bool:
    """True when every part of the command is a known read-only program and nothing is redirected to a file."""
    if re.search(r"(?<![0-9&])>(?!&)|>>|\$\(|`", re.sub(r"[0-9]*>\s*/dev/null", "", command)):
        return False
    for part in re.split(r"\|\||&&|[;|\n&]", command):
        words = [w for w in _words(part) if not re.fullmatch(r"[A-Za-z_]\w*=.*", w)]
        if not words:
            continue
        first = os.path.basename(words[0])
        if first == "git":
            sub = next((w for w in words[1:] if not w.startswith("-")), "")
            if sub not in GIT_READ_ONLY:
                return False
        elif first == "sed":
            if "-n" not in words or any(re.fullmatch(r"-[a-zA-Z]*i.*|--in-place.*", w) for w in words[1:]):
                return False
        elif first == "find":
            if any(w in ("-delete", "-exec", "-execdir", "-ok", "-fprint", "-fprintf") for w in words):
                return False
        elif first not in READ_ONLY:
            return False
    return True


def check_command(scope: Scope, command: str, cwd: str) -> Verdict | None:
    plain = _plain(command)
    if re.search(MANAGE_RX, plain):
        return Verdict(Rule(None, "no-command", "manage"), "Hard Decision blocked this: changing or removing rules, and "
                       "showing or changing vault values, is for the person only. You can run "
                       f"`{cli_name()} rule list`, `{cli_name()} vault list` and `{cli_name()} vault run -- <command>`.")
    for r in scope.rules:
        if r.kind == "no-command":
            try:
                hit = re.search(r.pattern, command) or re.search(r.pattern, plain)
            except re.error:
                hit = None
            if hit:
                return Verdict(r, _rule_message(r, "this command"))
    m = _ENV_WORD.search(plain)
    while m:
        if vault.is_secret_env_name(m.group(0)):
            return Verdict(Rule(None, "no-read", m.group(0)), _secret_message(m.group(0)))
        m = _ENV_WORD.search(plain, m.end())
    read_only = None
    for path in shell_paths(command, cwd, scope.root):
        v = check_path(scope, path, cwd, write=False)
        if v:
            return v
        v = check_path(scope, path, cwd, write=True)
        if v:
            if read_only is None:
                read_only = shell_read_only(command)
            if not read_only:
                return Verdict(v.rule, v.message + " (The command names that file and is not a plain read. "
                               "To look at it, use the Read tool or `cat`.)")
    for r in scope.rules:  # a literal file name inside a longer string, e.g. python -c "open('config/prod.yml')"
        if r.kind == "no-read" and not any(c in r.pattern for c in "*?[") and ("/" in r.pattern or "." in r.pattern):
            lit = r.pattern.strip().lstrip("./").rstrip("/")
            if lit and re.search(r"(?<![\w.\-])" + re.escape(lit) + r"(?![\w\-])", plain):
                return Verdict(r, _rule_message(r, f"a command that names {lit}"))
    return None


# ---------------------------------------------------------------- one tool call

_PATCH_FILE = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+?)\s*$", re.M)


def check_tool(scope: Scope, tool_name: str, tool_input, cwd: str) -> Verdict | None:
    tool = (tool_name or "").lower()
    ti = tool_input if isinstance(tool_input, dict) else {"input": tool_input}
    if tool in SHELL_TOOLS:
        cmd = ti.get("command") or ti.get("cmd") or ""
        if isinstance(cmd, list):
            cmd = " ".join(shlex.quote(str(c)) for c in cmd)
        return check_command(scope, str(cmd), str(ti.get("workdir") or ti.get("cwd") or cwd))
    if tool == "apply_patch":
        text = "\n".join(str(v) for v in ti.values() if isinstance(v, str))
        for path in _PATCH_FILE.findall(text):
            v = check_path(scope, path, cwd, write=True)
            if v:
                return v
        return None
    if tool in READ_TOOLS or tool in WRITE_TOOLS:
        for key in ("file_path", "notebook_path", "path"):
            if isinstance(ti.get(key), str) and ti[key]:
                v = check_path(scope, ti[key], cwd, write=tool in WRITE_TOOLS)
                if v:
                    return v
        if tool == "grep" and isinstance(ti.get("glob"), str) and not any(c in ti["glob"] for c in "*?[{"):
            return check_path(scope, ti["glob"], cwd, write=False)
        return None
    if tool in ("glob", "ls"):  # these list names, not contents
        return None
    # Any other tool (MCP servers, new built-ins): check whatever looks like a command or a file path.
    reads = bool(re.search(r"read|get|list|search|view|fetch|find|stat", tool))
    for key, val in _strings(ti):
        k = key.lower()
        if k in ("command", "cmd", "script"):
            v = check_command(scope, val, cwd)
        elif re.search(r"path|file|uri|dest|source|target", k) and len(val) < 2048:
            v = check_path(scope, val[7:] if val.startswith("file://") else val, cwd, write=not reads)
        else:
            v = None
        if v:
            return v
    return None


def _strings(obj, key: str = "", depth: int = 0):
    if depth > 4:
        return
    if isinstance(obj, str):
        yield key, obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _strings(v, str(k), depth + 1)
    elif isinstance(obj, list):
        for v in obj[:200]:
            yield from _strings(v, key, depth + 1)


# ---------------------------------------------------------------- messages

def cli_name() -> str:
    """How an agent should call this program: the short name when it is on PATH, else the form the hooks use."""
    if shutil.which("hard-decision"):
        return "hard-decision"
    return integrations.hook_command("claude").rsplit(" hook ", 1)[0]


def _secret_message(name: str) -> str:
    return (f"Hard Decision blocked this: {name} holds secret values, and agents may use those but not read them. "
            f"Run the command that needs them as `{cli_name()} vault run -- <command>`: it gets the values as "
            f"environment variables and its output has them hidden. `{cli_name()} vault list` shows the names. "
            "Do not look for another way to read the file.")


def _rule_message(r: Rule, what: str) -> str:
    why = r.reason or KIND_HELP[r.kind]
    msg = f"Hard Decision {r.label} blocked {what}: {why}."
    if r.decision_text:
        msg += f" It enforces approved decision #{r.decision_id}: {core._clean(r.decision_text)[:300]}"
    return msg + (" This rule is checked by code and was set by a person on this project. Do not look for another "
                  "way to do the same thing; if the task needs it, stop and tell the person.")


def describe(r: Rule) -> str:
    text = {"no-command": f"Shell commands matching /{r.pattern}/ are refused",
            "no-read": f"Files matching {r.pattern} cannot be read or changed",
            "no-edit": f"Files matching {r.pattern} cannot be changed",
            "must-pass": f"`{r.pattern}` must succeed before you finish a turn"}[r.kind]
    return text + (f" ({r.reason})" if r.reason else "") + "."


def context_note(cwd: str, *, cfg=None, limit: int = 1800) -> str:
    """What the SessionStart hook tells the agent about the rules and the vault. Empty when there is nothing to say."""
    try:
        scope = load_scope(cwd, cfg=cfg)
        if not scope:
            return ""
        secret_names = vault.names(scope.root)
    except Exception:
        return ""
    lines = []
    if scope.rules:
        lines.append(f"Hard Decision also enforces {len(scope.rules)} rule(s) here. Code checks them before each tool "
                     "call; a refused call cannot be worked around, so plan with them:")
        lines += [f"- {describe(r)}" for r in scope.rules]
    if secret_names:
        shown = ", ".join(n for n, _ in secret_names[:40]) + (" ..." if len(secret_names) > 40 else "")
        lines.append(f"Secrets: you cannot read .env files or the vault. To use their values, run "
                     f"`{cli_name()} vault run -- <command>`; the command gets them as environment variables. "
                     f"Names available: {shown}.")
    text = "\n".join(lines)
    return text if len(text) <= limit else text[:limit - 60].rsplit("\n", 1)[0] + f"\n(More: `{cli_name()} rule list`.)"


# ---------------------------------------------------------------- must-pass checks (Stop hook)

def _fingerprint(root: str) -> str | None:
    """Changes when the working tree does. None outside a git repository, where the checks always run."""
    try:
        kw = {"cwd": root, "capture_output": True, "timeout": 10}
        head = subprocess.run(["git", "rev-parse", "HEAD"], **kw)  # noqa: S603,S607
        status = subprocess.run(["git", "status", "--porcelain", "-z", "--untracked-files=all"], **kw)  # noqa: S603,S607
        if status.returncode != 0:
            return None
    except (OSError, subprocess.SubprocessError):
        return None
    h = hashlib.sha256(head.stdout + b"\0" + status.stdout)
    for entry in status.stdout.split(b"\0"):
        name = entry[3:].decode("utf-8", "replace")
        try:
            st = os.stat(os.path.join(root, name))
            h.update(f"{name}:{st.st_mtime_ns}:{st.st_size}".encode())
        except OSError:
            pass
    return h.hexdigest()


def _state_file(root: str) -> Path:
    return integrations.cache_dir() / f"guard-{hashlib.sha256(root.encode()).hexdigest()[:24]}.json"


def run_checks(scope: Scope) -> list[tuple[Rule, int, str]]:
    """Run every must-pass command; return the failures as (rule, exit code, last output)."""
    failures = []
    masker_items = vault.entries(scope.root)
    for r in scope.rules:
        if r.kind != "must-pass":
            continue
        try:
            p = subprocess.run(r.pattern, shell=True, cwd=scope.root, stdin=subprocess.DEVNULL,  # noqa: S602
                               env=vault.child_env(masker_items),  # tests often need the project's keys
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=CHECK_TIMEOUT)
            code, out = p.returncode, p.stdout.decode("utf-8", "replace")
        except subprocess.TimeoutExpired as e:
            code, out = 124, (e.stdout or b"").decode("utf-8", "replace") + f"\n(stopped after {CHECK_TIMEOUT} seconds)"
        except OSError as e:
            code, out = 126, str(e)
        if code != 0:
            failures.append((r, code, vault.Masker(masker_items).text(out)[-2500:].strip()))
    return failures


def check_stop(scope: Scope, session_id: str) -> tuple[str, str]:
    """('allow' | 'block' | 'gave-up', message) for an agent that wants to finish its turn."""
    if not any(r.kind == "must-pass" for r in scope.rules):
        return "allow", ""
    sf = _state_file(scope.root)
    try:
        state = json.loads(sf.read_text()) if sf.is_file() else {}
    except ValueError:
        state = {}
    rule_ids = sorted(r.id for r in scope.rules if r.kind == "must-pass")
    fp = _fingerprint(scope.root)
    if fp and state.get("passed") == fp and state.get("rules") == rule_ids:
        return "allow", ""  # nothing changed since these checks last passed
    failures = run_checks(scope)
    blocks = state.get("blocks", {})
    if not failures:
        blocks.pop(session_id, None)
        _save_state(sf, {"passed": _fingerprint(scope.root), "rules": rule_ids, "blocks": blocks})
        return "allow", ""
    n = blocks.get(session_id, 0) + 1
    names = "; ".join(f"`{r.pattern}` (rule #{r.id})" for r, _, _ in failures)
    if n > MAX_STOP_BLOCKS:
        blocks.pop(session_id, None)
        _save_state(sf, {"passed": None, "rules": rule_ids, "blocks": blocks})
        return "gave-up", (f"Hard Decision: the agent stopped although a required check still fails after "
                           f"{MAX_STOP_BLOCKS} attempts to fix it: {names}. The work is not in a passing state.")
    blocks[session_id] = n
    _save_state(sf, {"passed": None, "rules": rule_ids, "blocks": dict(list(blocks.items())[-50:])})
    parts = [f"Hard Decision: you cannot finish yet. {len(failures)} required check(s) failed "
             f"(attempt {n} of {MAX_STOP_BLOCKS}). Fix the cause; do not weaken or skip the check."]
    for r, code, out in failures:
        parts.append(f"\nRule #{r.id}: `{r.pattern}` exited with {code}." + (f" ({r.reason})" if r.reason else "")
                     + (f"\n{out}" if out else ""))
    return "block", "\n".join(parts)


def _save_state(path: Path, state: dict) -> None:
    try:
        path.write_text(json.dumps(state))
    except OSError:
        pass


# ---------------------------------------------------------------- hook entry point

def run_guard(agent: str, stdin_text: str, *, cfg=None) -> str:
    """Return what the PreToolUse or Stop hook prints. Never raises: a failure to check refuses the tool call."""
    try:
        event = json.loads(stdin_text) if stdin_text.strip() else {}
    except ValueError:
        event = {}
    name = event.get("hook_event_name") or "PreToolUse"
    cwd = event.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    try:
        scope = load_scope(cwd, cfg=cfg)
        if scope is None:
            return ""
        if name in ("Stop", "SubagentStop"):
            result, message = check_stop(scope, str(event.get("session_id") or "-"))
            if result != "allow":
                _log(agent, name, cwd, result, "must-pass", message[:300])
            if result == "block":
                return json.dumps({"decision": "block", "reason": message})
            return json.dumps({"systemMessage": message}) if result == "gave-up" else ""
        if name != "PreToolUse":
            return ""
        verdict = check_tool(scope, event.get("tool_name") or "", event.get("tool_input") or {}, cwd)
    except Exception as e:
        if name != "PreToolUse":
            return ""
        _log(agent, name, cwd, "error", e.__class__.__name__, "")
        return _deny("Hard Decision could not load this project's rules "
                     f"({e.__class__.__name__}), so it is refusing tool calls rather than let one through unchecked. "
                     "Tell the person to run `hard-decision doctor` in their own terminal.")
    if not verdict:
        return ""
    _log(agent, name, cwd, "blocked", verdict.rule.label, _what(event))
    return _deny(verdict.message)


def _deny(reason: str) -> str:
    return json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                              "permissionDecisionReason": reason}})


def _what(event: dict) -> str:
    from .redact import redact
    ti = event.get("tool_input") or {}
    what = ti.get("command") or ti.get("file_path") or ti.get("path") or "" if isinstance(ti, dict) else ""
    return f"{event.get('tool_name')}: {redact(str(what))[0][:300]}"


def _log(agent: str, event: str, cwd: str, result: str, rule: str, what: str) -> None:
    try:
        with open(integrations.cache_dir() / "guard-log.jsonl", "a") as f:
            f.write(json.dumps({"at": int(time.time()), "agent": agent, "event": event, "cwd": cwd, "result": result,
                                "rule": rule, "what": what}) + "\n")
    except OSError:
        pass


def recent_blocks(n: int = 20) -> list[dict]:
    f = integrations.cache_dir() / "guard-log.jsonl"
    if not f.is_file():
        return []
    out = []
    for line in f.read_text().splitlines()[-n:]:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def run_by_agent() -> bool:
    """True when this process was started by a coding agent rather than typed by a person."""
    return any(os.environ.get(k) for k in AGENT_ENV)
