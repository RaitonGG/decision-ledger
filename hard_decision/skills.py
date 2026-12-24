"""Skills: what coding agents on this computer can load, what they actually used, and which ones do the same job.

Everything here reads local files and runs without an AI model. Two skills are compared only when the same agent
can load both. The comparison looks at wording (names and descriptions), so it finds likely overlaps, not certain
ones: the interface says so, and a person makes the choice.
"""
from __future__ import annotations

import json
import math
import os
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from . import core

AGENT_NAME = {"claude": "Claude Code", "codex": "Codex"}
MAX_SKILL_BYTES = 512 * 1024
SIMILAR = 0.35       # shared-wording score at which two skills are shown as a possible overlap
STRONG = 0.50        # ... and at which the page says they do the same job
_NAME = r"[A-Za-z0-9][A-Za-z0-9_.\-]*"


@dataclass
class Skill:
    id: str                 # unique within an inventory; "plugin:name" for plugin skills
    name: str
    description: str
    path: str               # the SKILL.md file
    where: str              # "project", "personal" or "plugin <name>"
    agents: set[str]
    body: str = ""
    manual_only: bool = False   # the agent cannot start it by itself
    files: int = 0              # helper files next to SKILL.md
    plugin: str = ""            # "name@marketplace" for plugin skills
    sessions: int = 0           # sessions in this project that used it
    last_used_at: int = 0

    @property
    def lines(self) -> int:
        return sum(1 for l in self.body.splitlines() if l.strip())


# ---------------------------------------------------------------- reading SKILL.md

def _frontmatter(text: str) -> tuple[dict, str]:
    """The top-level keys of a SKILL.md header. Handles plain, quoted and block (| or >) values; no YAML dependency."""
    m = re.match(r"\ufeff?---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)", text, re.S)
    if not m:
        return {}, text
    out: dict[str, str] = {}
    key = None
    for line in m.group(1).splitlines():
        top = re.match(r"([A-Za-z][\w\-]*):[ \t]*(.*)$", line)
        if top:
            key, val = top.group(1).lower(), top.group(2).strip()
            out[key] = "" if re.fullmatch(r"[|>][+\-]?\d?", val) else val
        elif key and line[:1] in (" ", "\t") and line.strip():
            out[key] = (out[key] + " " + line.strip()).strip()
    for k, v in out.items():
        if len(v) > 1 and v[0] == v[-1] and v[0] in "\"'":
            out[k] = v[1:-1].replace('\\"', '"').replace("''", "'")
    return out, text[m.end():]


def _read_skill(folder: Path, agent: str, where: str, prefix: str = "", plugin: str = "") -> Skill | None:
    f = folder / "SKILL.md"
    try:
        if not f.is_file() or f.stat().st_size > MAX_SKILL_BYTES:
            return None
        text = f.read_text(errors="replace")
        files = sum(1 for x in folder.iterdir() if x.name != "SKILL.md" and not x.name.startswith("."))
    except OSError:
        return None
    head, body = _frontmatter(text)
    # Claude Code names a skill after its folder; Codex uses the name in the header.
    name = folder.name if agent == "claude" else (head.get("name") or folder.name)
    name = re.sub(r"\s+", "-", name.strip())[:100]
    desc = " ".join((head.get("description", "") + " " + head.get("when_to_use", "")).split())
    manual = head.get("disable-model-invocation", "").lower() == "true"
    if agent == "codex":
        try:
            manual = bool(re.search(r"allow_implicit_invocation:\s*false", (folder / "agents" / "openai.yaml").read_text()))
        except OSError:
            manual = False
    return Skill(id=prefix + name, name=prefix + name, description=desc[:2000], path=str(f), where=where, agents={agent},
                 body=body, manual_only=manual, files=files, plugin=plugin)


def _home(var: str, default: str) -> Path:
    return Path(os.environ.get(var) or Path.home() / default)


def _claude_plugins() -> list[tuple[str, Path]]:
    home = _home("CLAUDE_CONFIG_DIR", ".claude")
    try:
        installed = json.loads((home / "plugins" / "installed_plugins.json").read_text()).get("plugins", {})
    except (OSError, ValueError, AttributeError):
        return []
    try:
        enabled = json.loads((home / "settings.json").read_text()).get("enabledPlugins") or {}
    except (OSError, ValueError, AttributeError):
        enabled = {}
    out = []
    for key, entries in installed.items():
        entries = entries if isinstance(entries, list) else [entries]
        if enabled.get(key) and entries and isinstance(entries[-1], dict) and entries[-1].get("installPath"):
            out.append((key, Path(entries[-1]["installPath"])))
    return out


def _codex_config() -> tuple[set[str], set[str]]:
    """(enabled plugin keys, disabled SKILL.md paths) from config.toml. tomllib needs Python 3.11, so this reads two tables."""
    plugins, off, table, path = set(), set(), "", ""
    try:
        lines = (_home("CODEX_HOME", ".codex") / "config.toml").read_text().splitlines()
    except OSError:
        return plugins, off
    for line in lines:
        line = line.strip()
        if line.startswith("["):
            table, path = line, ""
            continue
        m = re.match(r'(\w+)\s*=\s*(.+)$', line)
        if not m:
            continue
        key, val = m.group(1), m.group(2).strip()
        plug = re.fullmatch(r'\[plugins\."?([^"\]]+)"?\]', table)
        if plug and key == "enabled" and val.startswith("true"):
            plugins.add(plug.group(1))
        if table == "[[skills.config]]":
            if key == "path":
                path = val.strip("\"'")
            elif key == "enabled" and val.startswith("false") and path:
                p = Path(os.path.expanduser(path))
                off.add(os.path.realpath(p if p.name == "SKILL.md" else p / "SKILL.md"))
    return plugins, off


def _version_key(p: Path):
    return [int(x) if x.isdigit() else 0 for x in re.split(r"[.\-]", p.name)]


def _project_dirs(folders: list[str]) -> list[Path]:
    """Each folder and its parents up to the repository root. Without a repository, only the folder itself."""
    out: list[Path] = []
    for folder in folders:
        here = Path(folder).resolve()
        chain = [here, *here.parents]
        root = next((i for i, d in enumerate(chain) if (d / ".git").exists()), 0)
        out += [d for d in chain[:root + 1] if d not in out and d != Path.home()]
    return out


def _claude_hidden(folders: list[str]) -> set[str]:
    """Skills set to "off" with skillOverrides in Claude Code's settings. Later files win."""
    state: dict[str, str] = {}
    files = [_home("CLAUDE_CONFIG_DIR", ".claude") / "settings.json"]
    for f in folders:
        files += [Path(f) / ".claude" / "settings.json", Path(f) / ".claude" / "settings.local.json"]
    for f in files:
        try:
            state.update(json.loads(f.read_text()).get("skillOverrides") or {})
        except (OSError, ValueError, AttributeError, TypeError):
            continue
    return {k for k, v in state.items() if v == "off"}


def inventory(folders: list[str]) -> list[Skill]:
    """Skills the agents can load in these code folders, from the locations each agent documents."""
    found: list[Skill] = []

    def add_dir(base: Path, agent: str, where: str, prefix: str = "", plugin: str = "") -> None:
        if not base.is_dir():
            return
        for d in sorted(base.iterdir()):
            if d.is_dir() and not d.name.startswith("."):
                s = _read_skill(d, agent, where, prefix, plugin)
                if s:
                    found.append(s)

    codex_home = _home("CODEX_HOME", ".codex")
    add_dir(_home("CLAUDE_CONFIG_DIR", ".claude") / "skills", "claude", "personal")
    add_dir(Path.home() / ".agents" / "skills", "codex", "personal")
    add_dir(codex_home / "skills", "codex", "personal")
    add_dir(codex_home / "skills" / ".system", "codex", "built in")
    for key, path in _claude_plugins():
        name = key.split("@")[0]
        add_dir(path / "skills", "claude", f"plugin {name}", f"{name}:", key)
    plugins, off = _codex_config()
    for key in sorted(plugins):
        name, _, market = key.partition("@")
        versions = [v for v in (codex_home / "plugins" / "cache" / market / name).glob("*") if v.is_dir()]
        if versions:
            add_dir(max(versions, key=_version_key) / "skills", "codex", f"plugin {name}", f"{name}:", key)
    for d in _project_dirs(folders):
        add_dir(d / ".claude" / "skills", "claude", "project")
        add_dir(d / ".agents" / "skills", "codex", "project")
    hidden = _claude_hidden(folders)

    # One file reached twice (a symlink shared by both agents) is one skill.
    out: dict[str, Skill] = {}
    for s in found:
        real = os.path.realpath(s.path)
        if (real in off and s.agents == {"codex"}) or (s.name in hidden and s.agents == {"claude"}):
            continue
        if real in out:
            out[real].agents |= s.agents
            out[real].manual_only = out[real].manual_only and s.manual_only
        else:
            out[real] = s
    # The same skill under the same name in several places (a project's copy for each agent, or your own copy too)
    # is one skill as well: there is nothing to choose between.
    same: dict[tuple, Skill] = {}
    for s in out.values():
        first = same.setdefault((s.name, s.description, s.body), s)
        if first is not s:
            first.agents |= s.agents
            first.manual_only = first.manual_only and s.manual_only
            if s.where == "project":
                first.where, first.path = s.where, s.path
    result = list(same.values())
    # Claude Code: a personal skill hides a project skill with the same name.
    mine = {s.name for s in result if s.where == "personal" and "claude" in s.agents}
    for s in result:
        if s.where == "project" and s.name in mine:
            s.agents.discard("claude")
    result = [s for s in result if s.agents]
    seen = Counter(s.id for s in result)
    for s in result:
        if seen[s.id] > 1:
            s.id = f"{s.name} ({short_path(s.path)})"
    return sorted(result, key=lambda s: s.id.lower())


def short_path(path: str) -> str:
    folder = os.path.dirname(path)
    home = str(Path.home())
    return "~" + folder[len(home):] if folder.startswith(home + os.sep) else folder


# ---------------------------------------------------------------- which skills do the same job

_STOP = set("""a an and any are as asks asked at be before both but by can code do does e.g. each for from get has have how if in into
is it its just like make makes me my new not of on one only or other out over per project run runs set should so some such task tasks than that
the their them then there these they this those to up use used user users uses using via want wants was way what when whenever where
whether which while who will with without work works would you your skill skills claude codex agent agents trigger triggers also
file files need needs mention mentions request requests exact values across whole decides""".split())
# What a skill does to its subject. Building something and reviewing it are different jobs, even with the same subject.
_JOBS = {
    "review": "review reviews audit audits critique critiques inspect check checks assess evaluate judge survey find findings report".split(),
    "build": "build builds create creates write writes implement implements generate generates produce design designs add adds edit edits "
             "polish polishes animate choose chooses".split(),
    "deploy": "deploy deploys publish ship release host hosting".split(),
    "move": "migrate migrates convert converts install installs import imports".split(),
    "teach": "explain glossary vocabulary teach reference".split(),
}
_JOB_OF = {w: job for job, ws in _JOBS.items() for w in ws}


_SAME = {"motion": "animation", "animate": "animation", "animated": "animation", "slides": "presentation", "slide": "presentation",
         "deck": "presentation", "decks": "presentation", "pptx": "presentation", "powerpoint": "presentation",
         "xlsx": "spreadsheet", "excel": "spreadsheet", "docx": "word"}


def _stem(w: str) -> str:
    w = _SAME.get(w, w)
    for end in ("ations", "ation", "ings", "ing", "ers", "or", "ies", "es", "ed", "s", "e"):
        if w.endswith(end) and len(w) - len(end) >= 4:
            return w[:-len(end)]
    return w


def _tokens(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z][a-z0-9+#]+", text.lower()) if w not in _STOP]


def _job(s: Skill) -> str | None:
    """The first thing the description says the skill does."""
    for w in _tokens(s.description)[:6]:
        if w in _JOB_OF:
            return _JOB_OF[w]
    return next((_JOB_OF[w] for w in _tokens(s.name.split(":")[-1].replace("-", " ")) if w in _JOB_OF), None)


def _vector(s: Skill) -> Counter:
    c: Counter = Counter()
    for w in _tokens(s.description):
        if w not in _JOB_OF:
            c[_stem(w)] += 1
    c = Counter({w: 1 + math.log(n) for w, n in c.items()})
    for w in re.findall(r"[a-z][a-z0-9+#]+", _last(s)):
        if w == "skill" or (w not in _STOP and w not in _JOB_OF):
            c[_stem(w)] += 1.5
    return c


def _last(s: Skill) -> str:
    return s.name.split(":")[-1].lower()


def _same_name(a: Skill, b: Skill) -> bool:
    """pdf and other:pdf, or create-skill and skill-creator."""
    def parts(s):
        return {_stem(w) for w in re.findall(r"[a-z0-9]+", _last(s))}
    return parts(a) == parts(b)


def _file_types(s: Skill) -> set[str]:
    return set(re.findall(r"\.(docx|xlsx|pptx|pdf|csv|ipynb|fig|psd|svg|epub)\b", s.description.lower()))


def _refers_to(a: Skill, b: Skill) -> bool:
    """a names b as a separate skill ("for critiquing use review-animations"): the split, or the hand-off, is on purpose."""
    n = re.escape(b.name.split(":")[-1])
    if _last(a) == _last(b):
        return False
    text = a.description + "\n" + a.body
    if "-" in n:
        return bool(re.search(rf"(?<![\w\-]){n}(?![\w\-])", text))
    # A one-word name is often an ordinary word (`animate`, `pdf`), so it only counts right next to the word "skill".
    return bool(re.search(rf"\bskill\b[^.\n]{{0,30}}[`\"'/$]{n}[`\"'\s.,)]|[`\"'/$]{n}[`\"']?\s+skill\b", text, re.I))


def similarity(skills: list[Skill]) -> dict[tuple[int, int], float]:
    """Wording overlap for every comparable pair, 0..1. Rare shared words count for more than common ones."""
    vecs = [_vector(s) for s in skills]
    df = Counter(w for v in vecs for w in v)
    n = len(skills)
    weighted = [{w: c * math.log((n + 6) / (df[w] + .5)) for w, c in v.items()} for v in vecs]
    norms = [math.sqrt(sum(x * x for x in v.values())) or 1 for v in weighted]
    out = {}
    for i in range(n):
        for j in range(i + 1, n):
            a, b = skills[i], skills[j]
            if not a.agents & b.agents:
                continue
            if a.body.strip() and a.body.strip() == b.body.strip():
                out[i, j] = 1.0
                continue
            if a.where == b.where and a.where.startswith("plugin "):
                continue  # one author split these on purpose
            score = sum(x * weighted[j].get(w, 0) for w, x in weighted[i].items()) / (norms[i] * norms[j])
            score += (SIMILAR if _same_name(a, b) else 0) + (.15 if _file_types(a) & _file_types(b) else 0)
            if score < SIMILAR:
                continue
            ja, jb = _job(a), _job(b)
            if (ja and jb and ja != jb) or _refers_to(a, b) or _refers_to(b, a):
                continue
            out[i, j] = min(.99, score)
    return out


# ---------------------------------------------------------------- what the agents actually used

_READS_SKILL = re.compile(r"\b(?:cat|head|tail|nl|less|bat|sed\s+-n)\b[^;|&>]*?SKILL\.md")
_SKILL_PATH = re.compile(rf"(?:/plugins/cache/[^/\s\"'\\]+/(?P<plugin>{_NAME})/[^/\s\"'\\]+/skills|"
                         rf"\.(?:agents|codex)/skills(?:/\.system)?)/(?P<name>{_NAME})/SKILL\.md")


def _when(stamp) -> int:
    import datetime as dt
    try:
        return int(dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return core.now()


def find_uses(lines) -> dict[tuple[str, str], int]:
    """{(agent, skill): last time} for one session's transcript lines (bytes). Reads tool calls, not conversation text.

    Claude Code: calls to its Skill tool, and skills a person started as /name.
    Codex has no skill tool: it opens the skill's SKILL.md, so a command that reads one counts as a use.
    """
    out: dict[tuple[str, str], int] = {}

    def add(agent, name, stamp):
        key = (agent, name.lower())
        out[key] = max(out.get(key, 0), _when(stamp))

    for raw in lines:
        if b'"Skill"' not in raw and b"SKILL.md" not in raw and b"<command-name>/" not in raw:
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("type") == "response_item":
            p = obj.get("payload") or {}
            if p.get("type") not in ("custom_tool_call", "function_call", "local_shell_call"):
                continue
            call = p.get("input") or p.get("arguments") or p.get("action") or ""
            call = (call if isinstance(call, str) else json.dumps(call)).replace("\\n", ";")
            for cmd in _READS_SKILL.finditer(call):
                for m in _SKILL_PATH.finditer(cmd.group(0)):
                    add("codex", (m["plugin"] + ":" if m["plugin"] else "") + m["name"], obj.get("timestamp"))
        elif obj.get("type") in ("user", "assistant"):
            content = (obj.get("message") or {}).get("content")
            if obj["type"] == "assistant":
                for b in content if isinstance(content, list) else []:
                    if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "Skill":
                        name = (b.get("input") or {}).get("skill")
                        if isinstance(name, str) and re.fullmatch(r"/?[\w.:\-]{1,120}", name):
                            add("claude", name.lstrip("/"), obj.get("timestamp"))
            else:
                text = content if isinstance(content, str) else "".join(
                    b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")
                m = re.match(r"\s*<command-", text) and re.search(r"<command-name>/([\w.:\-]{1,120})</command-name>", text)
                if m:  # kept with its slash: it may be a built-in command and not a skill
                    add("claude", "/" + m.group(1), obj.get("timestamp"))
    return out


def record_uses(db, project_id: int, uses: dict[tuple[str, str], int], session_id: str) -> int:
    with core.tx(db):
        for (agent, name), at in uses.items():
            db.execute("""INSERT INTO skill_uses(project_id,agent,skill,session_id,last_used_at) VALUES (?,?,?,?,?)
                          ON CONFLICT DO UPDATE SET last_used_at=max(last_used_at, excluded.last_used_at)""",
                       (project_id, agent, name, session_id, at))
    return len(uses)


def scan_history(db, actor, project, folders: list[str]) -> dict:
    """Read past session files of these folders for skill use only. No suggestions are made."""
    from . import importers
    core.require(db, actor, project, "import")
    sessions = 0
    for folder in folders:
        for agent in ("claude_code", "codex"):
            for t in importers.find_local_transcripts(folder, agent, limit=200):
                try:
                    with open(t["path"], "rb") as f:
                        uses = find_uses(f)
                except OSError:
                    continue
                sessions += 1
                record_uses(db, project["id"], uses, session_id(t["path"]))
    return {"sessions": sessions}


def session_id(path: str) -> str:
    """The session id both agents put at the end of a transcript's file name; the importer reads the same id inside it."""
    m = re.search(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$", Path(path).stem)
    return m.group(0) if m else Path(path).stem


# ---------------------------------------------------------------- groups, recommendation, choice

def overview(db, actor, project, folders: list[str]) -> dict:
    """Everything the Skills page shows."""
    core.require(db, actor, project, "read")
    skills = inventory(folders)
    used: dict[tuple[str, str], dict[str, int]] = {}
    for r in db.execute("SELECT * FROM skill_uses WHERE project_id=?", (project["id"],)):
        used.setdefault((r["agent"], r["skill"]), {})[r["session_id"]] = r["last_used_at"]
    known = set()
    for s in skills:
        prefix = s.name.split(":")[0] + ":" if ":" in s.name else ""
        sessions: dict[str, int] = {}
        for agent in s.agents:
            for key in {s.name.lower(), (prefix + Path(s.path).parent.name).lower()}:
                for k in ((agent, key), (agent, "/" + key)):
                    known.add(k)
                    sessions.update(used.get(k, {}))
        s.sessions, s.last_used_at = len(sessions), max(sessions.values(), default=0)
    settled, decided = set(), []
    by_id = {s.id: s for s in skills}
    for c in _choices(db, project["id"]):
        members = json.loads(c["members"])
        settled |= {frozenset((a, b)) for a in members for b in members if a != b}
        decided.append({**dict(c), "members": members, "missing": [m for m in members if m not in by_id]})
    # Used, but in none of the folders read here: built into the agent, provided by an app, or removed since.
    # A /name that matches no skill is left out, because it is usually a built-in command.
    other = [{"agent": a, "name": n, "sessions": len(v), "last_used_at": max(v.values())}
             for (a, n), v in sorted(used.items()) if (a, n) not in known and not n.startswith("/")]
    return {"skills": skills, "groups": _groups(skills, settled), "decided": decided, "other": other}


def _choices(db, project_id: int):
    """Choices still in force. A pick stops counting when its decision is rejected, archived or deleted."""
    return db.execute("""SELECT c.*, d.status, d.text FROM skill_choices c LEFT JOIN decisions d ON d.id=c.decision_id
                         WHERE c.project_id=? AND (c.chosen IS NULL OR (d.status IN ('approved','pending') AND d.archived_at IS NULL))
                         ORDER BY c.decided_at DESC, c.id DESC""", (project_id,)).fetchall()


def _groups(skills: list[Skill], settled: set[frozenset]) -> list[dict]:
    """Sets of skills where every pair overlaps, strongest first. A skill is asked about once at a time."""
    pairs = {k: v for k, v in similarity(skills).items() if frozenset((skills[k[0]].id, skills[k[1]].id)) not in settled}
    groups: list[list[int]] = []
    taken: set[int] = set()
    for (i, j), _ in sorted(pairs.items(), key=lambda kv: -kv[1]):
        if i in taken or j in taken:
            home = next((g for g in groups if (i in g) != (j in g)), None)
            new = j if home and i in home else i
            if home and new not in taken and all((min(new, m), max(new, m)) in pairs for m in home):
                home.append(new)
                taken.add(new)
            continue
        groups.append([i, j])
        taken |= {i, j}
    out = []
    for g in groups:
        score = min(pairs[min(a, b), max(a, b)] for a in g for b in g if a != b)
        out.append(compare([skills[i] for i in g], score))
    return out


def compare(members: list[Skill], score: float | None = None) -> dict:
    """Which one to keep, with the facts behind it. The facts are countable things, not a judgement of quality."""
    points = {s.id: 0.0 for s in members}
    why: dict[str, list[str]] = {s.id: [] for s in members}
    against: dict[str, list[str]] = {s.id: [] for s in members}

    def favour(s, pts, reason):
        points[s.id] += pts
        why[s.id].append(reason)

    same_text = len({s.body.strip() for s in members}) == 1 and bool(members[0].body.strip())
    most = max(members, key=lambda s: s.sessions)
    if most.sessions and all(s.sessions < most.sessions for s in members if s is not most):
        others = max(s.sessions for s in members if s is not most)
        favour(most, 3 if not others or most.sessions >= 2 * others else 1.5,
               f"your agents already use it here ({_n(most.sessions, 'session')}, against {others or 'none'} for the other"
               f"{'s' if len(members) > 2 else ''})")
    for s in members:
        rest = [x for x in members if x is not s]
        if s.manual_only and not all(x.manual_only for x in members):
            points[s.id] -= 2
            against[s.id].append("the agent can't start it by itself; you have to ask for it by name")
        if s.where == "project" and not any(x.where == "project" for x in rest):
            favour(s, 2, "it lives in this project, so it was written for this code")
        if not s.description:
            points[s.id] -= 2
            against[s.id].append("it has no description, so the agent can't tell when to use it")
        if same_text:
            if s.where.startswith("plugin") and not any(x.where.startswith("plugin") for x in rest):
                favour(s, 1, "the text is identical, and the plugin copy is updated along with its plugin")
            continue
        if _says_when(s) and not any(_says_when(x) for x in rest):
            favour(s, 1, "its description says when to use it, which is what the agent goes by when it picks a skill")
        if s.lines >= 1.5 * max(x.lines for x in rest) and s.lines >= 20:
            favour(s, 1, f"its instructions are more detailed ({s.lines} lines, against {max(x.lines for x in rest)})")
        if s.files and not any(x.files for x in rest):
            favour(s, 1, f"it comes with {_n(s.files, 'helper file or folder', 'helper files or folders')}, and the "
                         f"other{'s have' if len(rest) > 1 else ' has'} none")
    ranked = sorted(members, key=lambda s: (-points[s.id], -s.sessions, -s.lines, s.id))
    best = ranked[0]
    margin = points[best.id] - points[ranked[1].id]
    reasons = list(why[best.id])
    for s in ranked[1:]:
        reasons += [f"with {s.id}, {r}" for r in against[s.id]]
    return {"members": ranked, "best": best, "reasons": reasons, "clear": margin >= 1.5, "tie": margin <= 0,
            "unsure": margin <= 0 and not reasons,  # nothing measurable speaks for either
            "for_others": [(s.id, why[s.id]) for s in ranked[1:] if why[s.id]],
            "score": score, "same_text": same_text,
            "agents": sorted(set.intersection(*(s.agents for s in members)))}


def _says_when(s: Skill) -> bool:
    return bool(re.search(r"\b(use (this|it|when|for|whenever|to)|when(ever)? (the|a|you|asked|someone))\b", s.description, re.I))


def _n(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else many or one + 's'}"


def pick(db, actor, project, folders: list[str], ids: list[str], chosen: str | None) -> dict:
    """Record a person's choice. Choosing one skill makes an approved decision, so agents are told. None keeps them all."""
    core.require(db, actor, project, "review")
    by_id = {s.id: s for s in inventory(folders)}
    ids = sorted(set(ids))
    if len(ids) < 2 or any(i not in by_id for i in ids) or (chosen is not None and chosen not in ids):
        raise core.Invalid("Those skills are no longer installed as shown. Reload the page and choose again.")
    group = compare([by_id[i] for i in ids])
    if not group["agents"]:
        raise core.Invalid("No single agent loads all of these skills, so there is nothing to choose between.")
    key = json.dumps(ids)
    if any(c["members"] == key for c in _choices(db, project["id"])):
        raise core.Invalid("You already chose between these. Undo that choice first.")
    did, status = None, None
    with core.tx(db):
        if chosen is not None:
            others = [i for i in ids if i != chosen]
            text = f"In {' and '.join(AGENT_NAME[x] for x in group['agents'])}, when a task fits both, use the skill `{chosen}`, not {' or '.join(f'`{o}`' for o in others)}."
            if len(others) > 1:
                text = text.replace("fits both", "fits more than one of them")
            facts = group["reasons"] if chosen == group["best"].id else []
            did = core.create_decision(db, actor, project, text, note="Chosen on the Skills page",
                                       rationale=("Reasons at the time: " + "; ".join(facts) + ".") if facts else "",
                                       source={"label": "Chosen on the Skills page, comparing " + ", ".join(ids), "kind": "manual"})
        db.execute("""INSERT INTO skill_choices(project_id,members,chosen,decision_id,decided_by,decided_at) VALUES (?,?,?,?,?,?)
                      ON CONFLICT(project_id,members) DO UPDATE SET chosen=excluded.chosen, decision_id=excluded.decision_id,
                      decided_by=excluded.decided_by, decided_at=excluded.decided_at""",
                   (project["id"], key, chosen, did, actor.user_id, core.now()))
        core.audit(db, actor, "skills.choose", "project", project["id"], members=ids, chosen=chosen)
    if did:
        try:
            core.review_decision(db, actor, did, True, note="Chosen on the Skills page")
            status = "approved"
        except core.Forbidden:   # the project wants a second person to approve
            status = "pending"
    return {"decision_id": did, "status": status}


def undo(db, actor, project, choice_id: int) -> None:
    core.require(db, actor, project, "review")
    c = db.execute("SELECT * FROM skill_choices WHERE id=? AND project_id=?", (choice_id, project["id"])).fetchone()
    if not c:
        raise core.NotFound("That choice was not found.")
    with core.tx(db):
        if c["decision_id"]:
            core.set_archived(db, actor, c["decision_id"], True)
        db.execute("DELETE FROM skill_choices WHERE id=?", (choice_id,))
        core.audit(db, actor, "skills.undo", "project", project["id"], members=json.loads(c["members"]))
