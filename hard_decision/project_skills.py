"""Project skills: skills kept inside a repository, so everyone who works on it gets them through git.

Claude Code reads .claude/skills and Codex reads .agents/skills, so a shared skill is stored in both, as two equal
copies. Copies are used instead of links because links do not survive a git checkout on every system.

Nothing is committed, downloaded or installed here. A person starts every change, and a copy that is replaced or
removed is moved to a folder next to the ledger first.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from . import core, skills
from .redact import redact

PLACES = {"codex": ".agents/skills", "claude": ".claude/skills"}
PLUGIN_FILE = "hard-decision-skills.json"
MAX_FILES, MAX_BYTES = 300, 10 * 1024 * 1024
_JUNK = {".git", ".DS_Store", "__pycache__", "node_modules", ".venv", "Thumbs.db"}
_KEYS = {"private-key", "anthropic-key", "openai-key", "stripe-key", "stripe-webhook-secret", "github-token", "gitlab-token",
         "slack-token", "aws-access-key", "google-api-key", "hard-decision-token"}


def roots(folders: list[str]) -> list[Path]:
    """The repository root of each folder, or the folder itself when it is not in a repository."""
    out: list[Path] = []
    for f in folders:
        here = Path(f).resolve()
        root = next((d for d in [here, *here.parents] if (d / ".git").exists()), here)
        if root.is_dir() and root != Path.home().resolve() and root not in out:
            out.append(root)
    return out


def _skip(name: str) -> bool:
    return name in _JUNK or name == ".env" or (name.startswith(".env.") and name != ".env.example")


def _files(folder: Path) -> dict[str, Path]:
    """The files that make up a skill. Refuses links that lead out of the folder, so nothing else is copied by accident."""
    base = folder.resolve()
    out: dict[str, Path] = {}
    total = 0
    for d, dirs, names in os.walk(base):
        for n in list(dirs):
            if _skip(n):
                dirs.remove(n)
            elif (Path(d) / n).is_symlink():
                raise core.Invalid(f"{folder.name} contains a linked folder ({n}). Replace the link with real files first.")
        for n in sorted(names):
            f = Path(d) / n
            if _skip(n):
                continue
            if not f.resolve().is_relative_to(base) or not f.is_file():
                raise core.Invalid(f"{folder.name} contains a link to something outside its own folder ({n}).")
            total += f.stat().st_size
            out[f.relative_to(base).as_posix()] = f
            if len(out) > MAX_FILES or total > MAX_BYTES:
                raise core.Invalid(f"{folder.name} is too large to share this way (over {MAX_FILES} files or "
                                   f"{MAX_BYTES // 1024 // 1024} MB).")
    return out


def digest(folder: Path) -> str | None:
    """A fingerprint of the skill's files. None when they cannot be read or copied."""
    try:
        h = hashlib.sha256()
        for rel, f in sorted(_files(folder).items()):
            h.update(rel.encode() + b"\0" + hashlib.sha256(f.read_bytes()).digest())
        return h.hexdigest()
    except (core.LedgerError, OSError):
        return None


def _place(root: Path, agent: str) -> Path:
    base = root / PLACES[agent]
    if not base.resolve().is_relative_to(root.resolve()):
        raise core.Invalid(f"{PLACES[agent]} is a link to a folder outside this project, so nothing is written there.")
    return base


def ignored(root: Path, name: str) -> list[str]:
    """Which copies git would leave out of a commit."""
    out = []
    for place in PLACES.values():
        try:
            r = subprocess.run(["git", "check-ignore", "-q", "--no-index", f"{place}/{name}/SKILL.md"], cwd=root,
                               capture_output=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return []
        if r.returncode == 0:
            out.append(place)
    return out


def status(root: Path) -> list[dict]:
    """Every skill in the project: in both places and equal ("same"), different ("differs"), or for one agent ("one")."""
    found: dict[str, dict[str, Path]] = {}
    for agent, place in PLACES.items():
        base = root / place
        for d in sorted(base.iterdir()) if base.is_dir() else []:
            if (d / "SKILL.md").is_file() and not d.name.startswith("."):
                found.setdefault(d.name, {})[agent] = d
    out = []
    for name, at in sorted(found.items()):
        if len(at) == 1:
            state = "one"
        else:
            a, b = (digest(d) for d in at.values())
            state = "same" if a and a == b else "differs"
        out.append({"name": name, "at": at, "state": state, "ignored": ignored(root, name), "personal": _personal(name, at)})
    return out


def _personal(name: str, at: dict[str, Path]) -> list[str]:
    """Agents for which this person also has their own, different skill with this name."""
    out = []
    for agent, base in (("claude", skills._home("CLAUDE_CONFIG_DIR", ".claude") / "skills"), ("codex", Path.home() / ".agents/skills")):
        mine = base / name
        if agent in at and (mine / "SKILL.md").is_file() and mine.resolve() != at[agent].resolve() and digest(mine) != digest(at[agent]):
            out.append(agent)
    return out


# ---------------------------------------------------------------- before sharing

_CLAUDE_ONLY = [(r"\$ARGUMENTS|(?m:^|\s)!`", "it uses Claude Code's $ARGUMENTS or !`command` syntax"),
                (r"\$\{?CLAUDE_|~/\.claude\b", "it uses Claude Code's own folders or variables"),
                (r"\bAskUserQuestion\b|\bsubagent_type\b|\b(?:Skill|Task|Agent) tool\b", "it calls tools by their Claude Code names")]
_CODEX_ONLY = [(r"\$\{?CODEX_|~/\.codex\b", "it uses Codex's own folders or variables"),
               (r"\brequest_user_input\b|\bupdate_plan\b|\bspawn_agent\b|\bapply_patch\b", "it calls tools by their Codex names")]
_OPEN = re.compile(r"\b(MIT|Apache|BSD|ISC|MPL|CC0|CC-BY|Unlicense|A?GPL|LGPL)\b")


def review(skill: skills.Skill, everything: list[skills.Skill] = ()) -> dict:
    """What a person should know before copying a skill into a repository: {"files", "stop", "notes"}."""
    folder = Path(skill.path).parent
    stop: list[str] = []
    notes: list[str] = []
    if skill.where == "built in":
        stop.append("It is built into the agent, so your teammates already have it.")
    if skill.plugin:
        stop.append("It comes with a plugin. Ask teammates to install the plugin instead.")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._\-]{0,63}", folder.name):
        stop.append("Its folder name has characters that don't work everywhere. Rename the folder first.")
    try:
        files = _files(folder)
    except core.Invalid as e:
        return {"files": [], "stop": stop + [str(e)], "notes": []}
    except OSError:
        return {"files": [], "stop": stop + ["Its files could not be read."], "notes": []}
    text = ""
    for rel, f in files.items():
        try:
            t = f.read_text()
        except (OSError, UnicodeDecodeError):
            continue
        text += t + "\n"
        _, kinds = redact(t, emails=False)
        found = sorted(set(kinds) & _KEYS)
        if found:
            stop.append(f"{rel} seems to contain a secret ({', '.join(found)}). Remove it first.")
        elif "assigned-secret" in kinds or "url-credentials" in kinds:
            notes.append(f"{rel} mentions a password or key. Make sure it isn't a real one.")
    head, body = skills._frontmatter((folder / "SKILL.md").read_text(errors="replace"))
    if not head.get("name") or not head.get("description"):
        notes.append("Its SKILL.md has no name or no description. Codex needs both to load it.")
    elif head["name"] != folder.name:
        notes.append(f"Codex will call it {head['name']} and Claude Code will call it {folder.name}, after its folder.")
    if head.get("disable-model-invocation", "").lower() == "true":
        notes.append("In Claude Code it only starts when someone asks for it by name. Codex ignores that setting.")
    if any(k in head for k in ("allowed-tools", "context", "hooks", "model", "agent")):
        notes.append("Its header has settings that only Claude Code uses. Codex ignores them.")
    for agent, checks in (("Codex", _CLAUDE_ONLY), ("Claude Code", _CODEX_ONLY)):
        why = [w for pat, w in checks if re.search(pat, body)]
        if why:
            notes.append(f"It may not fully work in {agent}: {', and '.join(why)}.")
    if str(Path.home()) in text:
        notes.append("It mentions a folder on your computer, which teammates don't have.")
    here = {s.name for s in everything if s.where == "project"}
    needs = [s.name for s in everything if s.name != skill.name and s.name not in here and s.agents & skill.agents
             and s.where in ("personal", "project") and skills._refers_to(skill, s)]
    if needs:
        notes.append(f"It mentions other skills that aren't in the project: {', '.join(sorted(set(needs))[:8])}.")
    lic = head.get("license", "") + " " + " ".join(
        f.read_text(errors="replace")[:1500] for rel, f in files.items() if re.fullmatch(r"(?i)(licen[cs]e|copying)(\.\w+)?", rel))
    if lic.strip() and not _OPEN.search(lic):
        notes.append("Its licence may not allow sharing copies. Read it first.")
    elif not lic.strip():
        notes.append("It has no licence. If someone else wrote it, check that you may share it.")
    return {"files": sorted(files), "stop": stop, "notes": notes}


# ---------------------------------------------------------------- changes

def _set_aside(folder: Path, keep: Path) -> None:
    keep.mkdir(parents=True, exist_ok=True, mode=0o700)
    dest = Path(tempfile.mkdtemp(prefix=time.strftime("%Y%m%d-%H%M%S-"), dir=keep)) / folder.name
    if folder.is_symlink():
        folder.unlink()   # only the link goes; what it points to is not ours
    else:
        shutil.move(str(folder), str(dest))


def _copy(source: Path, base: Path, name: str, keep: Path) -> None:
    """Put a full copy at base/name. The old copy, if any, is set aside only once the new one is complete."""
    files = _files(source)
    base.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".hard-decision-", dir=base))
    try:
        for rel, f in files.items():
            to = tmp / rel
            to.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, to)
        os.chmod(tmp, 0o755)
        if (base / name).exists() or (base / name).is_symlink():
            _set_aside(base / name, keep)
        os.replace(tmp, base / name)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _to_both(root: Path, source: Path, name: str, keep: Path) -> None:
    want = digest(source)
    bases = {_place(root, agent).resolve(): _place(root, agent) for agent in PLACES}   # one, if one links to the other
    for base in bases.values():
        if digest(base / name) != want or not (base / name).exists():
            _copy(source, base, name, keep)


def share(db, actor, project, root: Path, skill: skills.Skill, everything, keep: Path) -> str:
    """Copy a skill into the project for both agents. Returns its folder name."""
    core.require(db, actor, project, "manage")
    r = review(skill, everything)
    if r["stop"]:
        raise core.Invalid(r["stop"][0])
    source = Path(skill.path).parent
    want = digest(source)
    for agent in PLACES:
        there = _place(root, agent) / source.name
        if there.exists() and digest(there) != want:
            raise core.Invalid(f"The project already has a different skill called {source.name} in {PLACES[agent]}.")
    _to_both(root, source, source.name, keep)
    core.audit(db, actor, "skills.share", "project", project["id"], skill=source.name)
    return source.name


def sync(db, actor, project, root: Path, name: str, agent: str, keep: Path) -> None:
    """Make both copies equal to the one this agent has."""
    core.require(db, actor, project, "manage")
    s = _find(root, name)
    if agent not in s["at"]:
        raise core.Invalid("That copy no longer exists. Reload the page.")
    if digest(s["at"][agent]) is None:
        _files(s["at"][agent])   # raises with the reason
        raise core.Invalid("That copy could not be read.")
    _to_both(root, s["at"][agent], name, keep)
    core.audit(db, actor, "skills.sync", "project", project["id"], skill=name, source=agent)


def remove(db, actor, project, root: Path, name: str, keep: Path) -> None:
    core.require(db, actor, project, "manage")
    s = _find(root, name)
    for agent in s["at"]:
        folder = _place(root, agent) / name
        if folder.exists():
            _set_aside(folder, keep)
    core.audit(db, actor, "skills.unshare", "project", project["id"], skill=name)


def _find(root: Path, name: str) -> dict:
    s = next((s for s in status(root) if s["name"] == name), None)
    if not s:
        raise core.NotFound("That skill is not in the project any more.")
    return s


# ---------------------------------------------------------------- plugins the project asks people to install

def wanted_plugins(root: Path) -> list[dict]:
    """[{"agent", "plugin"}] from hard-decision-skills.json. The file comes from git, so odd entries are dropped."""
    try:
        rows = json.loads((root / PLUGIN_FILE).read_text()).get("plugins")
    except (OSError, ValueError, AttributeError):
        return []
    return [{"agent": r["agent"], "plugin": r["plugin"]} for r in (rows if isinstance(rows, list) else [])[:100]
            if isinstance(r, dict) and r.get("agent") in PLACES and isinstance(r.get("plugin"), str)
            and re.fullmatch(r"[\w.\-]{1,80}@[\w.\-]{1,80}", r["plugin"])]


def want_plugin(db, actor, project, root: Path, agent: str, plugin: str, on: bool) -> None:
    core.require(db, actor, project, "manage")
    f = root / PLUGIN_FILE
    if f.is_symlink():
        raise core.Invalid(f"{PLUGIN_FILE} is a link, so it was not changed.")
    entry = {"agent": agent, "plugin": plugin}
    rows = [r for r in wanted_plugins(root) if r != entry] + ([entry] if on else [])
    rows.sort(key=lambda r: (r["plugin"], r["agent"]))
    if rows:
        f.write_text(json.dumps({"plugins": rows}, indent=2) + "\n")
    elif f.exists():
        f.unlink()
    core.audit(db, actor, "skills.plugin", "project", project["id"], plugin=plugin, agent=agent, on=on)
