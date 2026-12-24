"""The vault: values an agent may use but not read (API keys, card numbers, the project's .env files).

How it works:

- A person stores a value with `hard-decision vault set NAME`. It is kept outside the project, in a file only
  this user account can read. A project's .env files count as part of the vault without being moved.
- The agent runs `hard-decision vault run -- <command>`. The command gets the values as environment variables.
  Its output passes through a filter that replaces each value (and its base64, hex and URL-encoded forms) with
  `[vault:NAME]` before the agent sees it.
- The guard (guard.py) refuses agent tool calls that read the vault file or a .env file, or that run the
  vault commands meant for a person (`vault show`, `vault set`, `vault rm`).

What it does not do: the store is not encrypted, and the command the agent runs holds the real values. A command
written to disguise a value (reversing it, printing it one character per line, saving it to another file) gets
past the output filter. The vault stops an agent from seeing secrets by accident or by a plain attempt; only a
separate operating-system account or a sandbox stops a determined one.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import threading
import urllib.parse
from pathlib import Path

GLOBAL = "*"                 # vault entries shared by every folder on this computer
MIN_MASK = 4                 # shorter values are passed to commands but cannot be hidden in output
MIN_MASK_ENV = 6             # .env files hold plenty of short settings (PORT=8000) that are not secrets
MASK_LINE = 12               # each line this long of a multi-line value (a private key) is hidden too
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_PLAIN = {"true", "false", "yes", "no", "on", "off", "none", "null", "localhost", "development", "production",
          "staging", "testing", "debug", "info", "warning", "error", "127.0.0.1", "0.0.0.0"}

# .env files hold real values; these endings mark the templates that are safe to read and commit.
ENV_TEMPLATES = ("example", "sample", "template", "dist", "defaults", "schema")


def is_secret_env_name(name: str) -> bool:
    """True for .env, .env.local, .env.production ...; false for .env.example and other templates, and for .envrc."""
    if name != ".env" and not name.startswith(".env."):
        return False
    return not any(part in ENV_TEMPLATES for part in name.lower().split(".")[2:])


# ---------------------------------------------------------------- the store

def store_path() -> Path:
    from .integrations import config_dir
    return config_dir() / "vault.json"


def _load() -> dict:
    f = store_path()
    if not f.is_file():
        return {}
    try:
        data = json.loads(f.read_text())
    except ValueError as e:
        raise RuntimeError(f"The vault file {f} is damaged ({e}). Nothing was changed.") from None
    return data if isinstance(data, dict) else {}


def _save(data: dict) -> None:
    f = store_path()
    f.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = f.with_name(f.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # never readable by other accounts, even briefly
    with os.fdopen(fd, "w") as out:
        json.dump(data, out, indent=2, sort_keys=True)
    os.replace(tmp, f)


def scope_key(root: str | os.PathLike) -> str:
    return os.path.realpath(root)


def check_name(name: str) -> str:
    if not _NAME.match(name or ""):
        raise ValueError("A vault name is letters, digits and _ only, and does not start with a digit (it becomes an "
                         "environment variable), for example STRIPE_KEY.")
    return name


def set_value(root: str | None, name: str, value: str) -> None:
    """Store a value for one folder, or for every folder when root is None."""
    check_name(name)
    if not value:
        raise ValueError("The value is empty.")
    data = _load()
    data.setdefault(scope_key(root) if root else GLOBAL, {})[name] = value
    _save(data)


def remove(root: str | None, name: str) -> bool:
    data = _load()
    scope = scope_key(root) if root else GLOBAL
    if name not in data.get(scope, {}):
        return False
    del data[scope][name]
    if not data[scope]:
        del data[scope]
    _save(data)
    return True


def stored(root: str) -> dict[str, tuple[str, str]]:
    """name -> (value, where) for the entries that apply to this folder; the folder's own entries win."""
    data = _load()
    out = {k: (v, "vault, every folder") for k, v in (data.get(GLOBAL) or {}).items()}
    out.update({k: (v, "vault") for k, v in (data.get(scope_key(root)) or {}).items()})
    return out


# ---------------------------------------------------------------- .env files

def env_files(root: str | os.PathLike) -> list[Path]:
    """The folder's own .env files that hold real values: .env first, then the rest by name."""
    try:
        found = [p for p in Path(root).iterdir() if is_secret_env_name(p.name) and p.is_file()]
    except OSError:
        return []
    return sorted(found, key=lambda p: (p.name != ".env", p.name))


_ENV_LINE = re.compile(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_.\-]*)\s*=\s*(.*)\Z", re.S)


def parse_env(text: str) -> dict[str, str]:
    """KEY=value lines as dotenv tools read them: optional `export`, quotes, # comments, multi-line "..." values."""
    out: dict[str, str] = {}
    lines = text.replace("\r\n", "\n").split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = _ENV_LINE.match(line)
        if not m:
            continue
        key, rest = m.group(1), m.group(2).strip()
        if rest[:1] in ("'", '"', "`"):
            q = rest[0]
            body = rest[1:]
            while _closing(body, q) < 0 and i < len(lines):  # the value runs over several lines
                body += "\n" + lines[i]
                i += 1
            end = _closing(body, q)
            val = body if end < 0 else body[:end]
            if q == '"':
                val = re.sub(r"\\(.)", lambda e: {"n": "\n", "r": "\r", "t": "\t"}.get(e.group(1), e.group(1)), val)
        else:
            val = re.split(r"\s+#", rest, maxsplit=1)[0].strip()
        out[key] = val
    return out


def _closing(body: str, q: str) -> int:
    i = 0
    while i < len(body):
        if body[i] == "\\" and q == '"':
            i += 2
            continue
        if body[i] == q:
            return i
        i += 1
    return -1


def read_env_file(path: os.PathLike) -> dict[str, str]:
    try:
        if os.path.getsize(path) > 1024 * 1024:
            return {}
        return parse_env(Path(path).read_text(errors="replace"))
    except OSError:
        return {}


# ---------------------------------------------------------------- what a folder's vault holds

def entries(root: str, extra_env_files: list[str] | None = None) -> list[dict]:
    """Every value the vault covers here. `inject` says whether `vault run` passes it to the command by default.

    Only .env and .env.local are passed by default: passing .env.production to a test run by accident would
    be worse than leaving it out. Values in the other .env files are still hidden from output.
    """
    out: dict[str, dict] = {}
    extra = {os.path.realpath(f) for f in extra_env_files or []}
    files = env_files(root) + [Path(f) for f in extra_env_files or [] if os.path.realpath(f) not in
                               {os.path.realpath(p) for p in env_files(root)}]
    for f in files:
        inject = f.name in (".env", ".env.local") or os.path.realpath(f) in extra
        for k, v in read_env_file(f).items():
            prev = out.get(k)
            if prev and prev["inject"] and not inject:
                out.setdefault(f"{k}\0{f.name}", {"name": k, "value": v, "where": f.name, "inject": False})
                continue
            out[k] = {"name": k, "value": v, "where": f.name, "inject": inject}
    for k, (v, where) in stored(root).items():
        if k in out and out[k]["value"] != v:  # still hide the .env value the vault entry replaces
            out[f"{k}\0env"] = {**out[k], "inject": False}
        out[k] = {"name": k, "value": v, "where": where, "inject": True}
    return list(out.values())


def names(root: str) -> list[tuple[str, str]]:
    """(name, where) pairs, safe to show an agent."""
    seen, out = set(), []
    for e in entries(root):
        if (e["name"], e["where"]) not in seen:
            seen.add((e["name"], e["where"]))
            out.append((e["name"], e["where"]))
    return sorted(out)


def maskable(entry: dict) -> bool:
    v = entry["value"]
    if entry["where"].startswith("vault"):
        return len(v) >= MIN_MASK
    return len(v) >= MIN_MASK_ENV and v.lower() not in _PLAIN and not v.isdigit()


# ---------------------------------------------------------------- hiding values in output

class Masker:
    """Replaces vault values in a byte stream, including a value split across two reads."""

    def __init__(self, items: list[dict]):
        table: dict[bytes, bytes] = {}
        for e in items:
            if not maskable(e):
                continue
            label = f"[vault:{e['name']}]".encode()
            for form in _forms(e["value"]):
                table.setdefault(form, label)
        self.table = table
        self.needles = sorted(table, key=len, reverse=True)
        self.rx = re.compile(b"|".join(re.escape(n) for n in self.needles)) if self.needles else None
        self.buf = b""

    def _held(self, buf: bytes) -> int:
        """How many bytes at the end of buf could be the start of a value that has not fully arrived."""
        longest = len(self.needles[0]) - 1 if self.needles else 0
        for k in range(min(longest, len(buf)), 0, -1):
            tail = buf[-k:]
            if any(n.startswith(tail) for n in self.needles):
                return k
        return 0

    def feed(self, chunk: bytes) -> bytes:
        if not self.rx:
            return chunk
        buf = self.buf + chunk
        cut = len(buf) - self._held(buf)
        out, pos = [], 0
        for m in self.rx.finditer(buf):
            if m.start() >= cut:
                break
            out.append(buf[pos:m.start()])
            out.append(self.table[m.group(0)])
            pos = m.end()
        if pos < cut:
            out.append(buf[pos:cut])
            pos = cut
        self.buf = buf[pos:]
        return b"".join(out)

    def flush(self) -> bytes:
        buf, self.buf = self.buf, b""
        return self.rx.sub(lambda m: self.table[m.group(0)], buf) if self.rx else buf

    def text(self, s: str) -> str:
        return (Masker.feed(self, s.encode("utf-8", "replace")) + self.flush()).decode("utf-8", "replace")


def _forms(value: str) -> set[bytes]:
    raw = value.encode("utf-8", "replace")
    forms = {raw, base64.b64encode(raw), base64.b64encode(raw).rstrip(b"="), base64.urlsafe_b64encode(raw),
             base64.urlsafe_b64encode(raw).rstrip(b"="), raw.hex().encode(), raw.hex().upper().encode(),
             urllib.parse.quote(value, safe="").encode(), urllib.parse.quote_plus(value).encode(),
             json.dumps(value)[1:-1].encode(), json.dumps(value, ensure_ascii=False)[1:-1].encode("utf-8", "replace")}
    if "\n" in value:
        forms |= {line.strip().encode("utf-8", "replace") for line in value.splitlines() if len(line.strip()) >= MASK_LINE}
    return {f for f in forms if len(f) >= MIN_MASK}


# ---------------------------------------------------------------- running a command with the values

def child_env(items: list[dict], only: list[str] | None = None) -> dict[str, str]:
    """This process's environment plus the vault's values."""
    env = dict(os.environ)
    passed = [e for e in items if e["inject"] and (not only or e["name"] in only)]
    # .env values first, vault entries last, so an entry a person stored wins over a file.
    for e in sorted(passed, key=lambda e: e["where"].startswith("vault")):
        env[e["name"]] = e["value"]
    env["HARD_DECISION_VAULT"] = "1"
    return env


def run(root: str, argv: list[str], *, only: list[str] | None = None, env_files_extra: list[str] | None = None,
        stdout=None, stderr=None, cwd: str | None = None) -> int:
    """Run argv with the vault's values in its environment; return its exit code. Its output is filtered."""
    items = entries(root, env_files_extra)
    env = child_env(items, only)
    out = stdout or getattr(sys.stdout, "buffer", sys.stdout)
    err = stderr or getattr(sys.stderr, "buffer", sys.stderr)
    try:
        proc = subprocess.Popen(argv, env=env, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)  # noqa: S603
    except FileNotFoundError:
        err.write(f"hard-decision vault run: command not found: {argv[0]}\n".encode())
        return 127
    except OSError as e:
        err.write(f"hard-decision vault run: could not start {argv[0]}: {e.strerror}\n".encode())
        return 126

    def pump(src, dst):
        masker = Masker(items)
        fd = src.fileno()
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            _write(dst, masker.feed(chunk))
        _write(dst, masker.flush())

    threads = [threading.Thread(target=pump, args=(proc.stdout, out), daemon=True),
               threading.Thread(target=pump, args=(proc.stderr, err), daemon=True)]
    for t in threads:
        t.start()
    try:
        code = proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        code = proc.wait()
    for t in threads:
        t.join(timeout=5)
    return code if code >= 0 else 128 - code


def _write(dst, data: bytes) -> None:
    if not data:
        return
    try:
        dst.write(data)
        dst.flush()
    except (BrokenPipeError, ValueError):
        pass


