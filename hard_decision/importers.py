"""Import conversations the user explicitly chooses and suggest candidate decisions.

Nothing here runs unless a person picks a file. The transcript itself is never stored:
only short, redacted excerpts of messages that produced a suggestion are kept, with a
reference (file, line, message id) and a hash of the original message for later checks.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import core
from .redact import redact

KINDS = ("claude_code", "codex", "text")
MAX_CANDIDATES = 50


@dataclass
class Message:
    line: int
    role: str
    text: str
    meta: dict = field(default_factory=dict)


_SYSTEMISH = re.compile(r"^\s*(<(command-|local-command|environment_context|user_instructions|system-reminder|permissions|INSTRUCTIONS)"
                        r"|# AGENTS\.md instructions|Caveat: The messages below"
                        r"|This session is being continued from a previous conversation)", re.I)
_REMINDER_BLOCK = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)


def _blocks_text(content, accept=("text", "input_text", "output_text")) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") in accept)
    return ""


def _claude_message(obj) -> Message | None:
    t = obj.get("type")
    # isCompactSummary: Claude Code's own summary written at compaction; the user's original words are earlier in the file.
    if t not in ("user", "assistant") or obj.get("isSidechain") or obj.get("isMeta") or obj.get("isCompactSummary"):
        return None
    msg = obj.get("message") or {}
    content = msg.get("content")
    if t == "user" and isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
        return None
    text = _REMINDER_BLOCK.sub("", _blocks_text(content)).strip()
    if not text or _SYSTEMISH.match(text):
        return None
    return Message(0, msg.get("role") or t, text, {"uuid": obj.get("uuid"), "session_id": obj.get("sessionId"),
                                                    "timestamp": obj.get("timestamp")})


def _codex_message(obj) -> Message | None:
    if obj.get("type") != "response_item":
        return None
    p = obj.get("payload") or {}
    if p.get("type") != "message" or p.get("role") not in ("user", "assistant"):
        return None
    text = _blocks_text(p.get("content")).strip()
    if not text or _SYSTEMISH.match(text):
        return None
    return Message(0, p["role"], text, {"uuid": p.get("id"), "timestamp": obj.get("timestamp")})


def detect_kind(first_lines: list[str]) -> str:
    for line in first_lines:
        try:
            obj = json.loads(line)
        except (ValueError, TypeError):
            return "text"
        if not isinstance(obj, dict):
            return "text"
        if obj.get("type") in ("session_meta", "response_item", "turn_context", "event_msg"):
            return "codex"
        if "sessionId" in obj or obj.get("type") in ("user", "assistant", "summary", "file-history-snapshot"):
            return "claude_code"
    return "text"


def parse(kind: str, data: bytes) -> tuple[list[Message], dict]:
    text = data.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if kind == "auto":
        kind = detect_kind([l for l in lines[:20] if l.strip()])
    info: dict = {"kind": kind}
    out: list[Message] = []
    if kind in ("claude_code", "codex"):
        fn = _claude_message if kind == "claude_code" else _codex_message
        for i, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if kind == "codex" and obj.get("type") == "session_meta":
                info["session_id"] = (obj.get("payload") or {}).get("id")
            if kind == "claude_code" and obj.get("sessionId"):
                info.setdefault("session_id", obj.get("sessionId"))
            m = fn(obj)
            if m:
                m.line = i
                m.meta.setdefault("session_id", info.get("session_id"))
                out.append(m)
    elif kind == "text":
        # Paragraph-separated text; "User:" / "Assistant:" prefixes set the role.
        role, buf, start = "unknown", [], 1
        def flush():
            if buf and "".join(buf).strip():
                out.append(Message(start, role, "\n".join(buf).strip()))
        for i, line in enumerate(lines, 1):
            m = re.match(r"^\s*(user|human|me|assistant|claude|codex|ai)\s*[:>]\s*(.*)$", line, re.I)
            if m:
                flush()
                who = m.group(1).lower()
                role = "user" if who in ("user", "human", "me") else "assistant"
                buf, start = [m.group(2)], i
            elif not line.strip():
                flush()
                buf, start = [], i + 1
            else:
                if not buf:
                    start = i
                buf.append(line)
        flush()
    else:
        raise core.Invalid(f"Unknown transcript format: {kind}")
    return out, info


def message_at(kind: str, path: Path, line: int) -> str | None:
    """Return the message text at a 1-based line of a transcript, or None if that line holds no message."""
    if kind == "text":
        msgs, _ = parse("text", Path(path).read_bytes())
        return next((m.text for m in msgs if m.line == line), None)
    with open(path, "rb") as f:
        for i, raw in enumerate(f, 1):
            if i == line:
                try:
                    obj = json.loads(raw)
                except ValueError:
                    return None
                m = (_claude_message if kind == "claude_code" else _codex_message)(obj)
                return m.text if m else None
    return None


# ---------------------------------------------------------------- heuristic detection (local, no AI)

_STRONG = [r"\b(?:we|i)(?:'ve| have)?\s+(?:decided|agreed|chosen|chose|settled on)\b", r"\bdecision\s*:", r"\bfrom now on\b",
           r"\bgoing forward\b", r"\bnever\b", r"\balways\b", r"\b(?:do not|don't|must not|mustn't|should not|shouldn't)\b",
           r"\blet'?s\s+(?:go with|use|keep|stick with|switch to)\b", r"\bremember (?:that|to)\b", r"\bstop (?:using|doing)\b",
           r"\bthat'?s (?:wrong|incorrect|not right|not what)\b", r"\bwe (?:will|won't|use|don't use)\b", r"\bthe rule is\b"]
_WEAK = [r"\bmust\b", r"\brequired?\b", r"\binstead of\b", r"\bprefer(?:red)?\b", r"\bactually\b", r"\bkeep (?:it|the|using)\b",
         r"\bno,", r"\bonly\b", r"\bshould\b", r"\bavoid\b", r"\bpolicy\b", r"\bconvention\b"]
_STRONG_RE = [re.compile(p, re.I) for p in _STRONG]
_WEAK_RE = [re.compile(p, re.I) for p in _WEAK]


def score_sentence(s: str) -> int:
    return 2 * sum(bool(r.search(s)) for r in _STRONG_RE) + sum(bool(r.search(s)) for r in _WEAK_RE)


def _sentences(text: str) -> list[str]:
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    abbrev = re.compile(r"\b(e\.g|i\.e|etc|vs|cf|approx|incl|no)\.", re.I)
    text = abbrev.sub(lambda m: m.group(0).replace(".", "\x00"), text)
    parts = re.split(r"(?<=[.!?])\s+|\n+", text)
    return [p.replace("\x00", ".").strip(" -*•\t") for p in parts if p.strip()]


# Words that carry no project-specific meaning. A decision needs some words outside this list.
_FILLER = set("""
a an the and or but so if then than that this these those it its it's they them their there here he she you your
yours me my mine we us our i i'm i've i'd i'll im ive is are was were be been being am do does did done doing don't
doesn't didn't not no yes ok okay okey yeah yep well actually just also even really maybe please right sure basically
like kind sort thing things stuff something anything everything nothing anyone everyone someone way lot lots bit
should must shall will would could can can't cannot won't wouldn't shouldn't mustn't may might need needs have has had
get got go going make made let let's lets want wanted say said tell told ask asked know think thought see look use used
only always never ever again now from now on still already yet too very much many more most some any all each every
other another one two first last next same different new old good bad better best fine great sure true false
to of in on at by for with about into onto over under up down out off as via per after before when where why how what
which who whom whose while until because since though although whether either neither nor both
""".split())
_DEICTIC_START = re.compile(r"^(?:and |but |so |also |ok(?:ay)?,? |actually,? |then,? )*(?:it|this|that|there|they|these|those|he|she|you)\b", re.I)
_COMPLAINT = re.compile(r"\b(?:i (?:never|didn't|did not)(?: even)? (?:ask(?:ed)?|tell|told|say|said|want(?:ed)?)"
                        r"|you (?:forgot|didn't|did not|should have|were supposed|keep|always|still)"
                        r"|why (?:did|do|are|is|does|would) (?:you|it|this|that)"
                        r"|i (?:don't|do not|didn't) (?:understand|get|know)|i'?ve never (?:seen|had)|this (?:is|was) (?:wrong|broken|bad))\b", re.I)
_PASTED_LINE = re.compile(r"^\s*(?:#{1,6} |[-*+] |\d+[.)] |> |\|)")


def _content_words(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9][a-z0-9'_-]*", s.lower()) if len(w) > 2 and w not in _FILLER}


def looks_pasted(text: str) -> bool:
    """A long message with document structure (headings, lists, tables, bold) was most likely pasted, not said."""
    lines = [l for l in text.splitlines() if l.strip()]
    if len(text) < 1200 or len(lines) < 6:
        return False
    structured = sum(bool(_PASTED_LINE.match(l)) for l in lines) + text.count("**") // 2
    return structured >= max(4, len(lines) // 4)


def reject_reason(s: str) -> str | None:
    """Why a sentence that matched decision phrasing is still not a useful suggestion, or None."""
    if s.endswith("?") or "?" in s[-3:]:
        return "question"
    if "**" in s or s.count("→") >= 2 or s.count("`") > 6 or s.count("/") > 8:
        return "formatted text"
    if _COMPLAINT.search(s):
        return "complaint about the agent"
    words = _content_words(s)
    if len(words) < 2:
        return "too vague on its own"
    if _DEICTIC_START.match(s) and len(words) < 5:
        return "depends on earlier context"
    return None


def _near_duplicate(a: set[str], b: set[str]) -> bool:
    if not a or not b:
        return False
    small, big = (a, b) if len(a) <= len(b) else (b, a)
    return len(small & big) / len(small) >= 0.8


def heuristic_candidates(messages: list[Message], *, include_assistant: bool = False, limit: int = MAX_CANDIDATES,
                         existing: list[str] | None = None) -> list[dict]:
    found = []
    for idx, m in enumerate(messages):
        if m.role == "assistant" and not include_assistant:
            continue
        if looks_pasted(m.text):
            continue
        picks = []
        for s in _sentences(m.text):
            if not (15 <= len(s) <= 400):
                continue
            sc = score_sentence(s)
            if sc >= 2 and not reject_reason(s):
                picks.append((sc, s))
        picks.sort(key=lambda x: -x[0])
        for sc, s in picks[:2]:
            found.append({"message_index": idx, "text": s, "score": sc, "why": "Phrasing that usually states a decision or correction"})
    found.sort(key=lambda c: (-c["score"], c["message_index"]))
    # Drop near-duplicates: of two similar sentences keep the more detailed one; never repeat an existing decision.
    seen = [_content_words(t) for t in (existing or [])]
    kept: list[tuple[dict, set]] = []
    for c in sorted(found, key=lambda c: -len(_content_words(c["text"]))):
        w = _content_words(c["text"])
        if any(_near_duplicate(w, e) for e in seen) or any(_near_duplicate(w, k) for _, k in kept):
            continue
        kept.append((c, w))
    out = [c for c, _ in kept]
    out.sort(key=lambda c: (-c["score"], c["message_index"]))
    return out[:limit]


def _norm(s: str) -> str:
    return re.sub(r"\W+", " ", s.lower()).strip()


def _excerpt(text: str, focus: str, width: int = 700) -> str:
    i = text.find(focus)
    if i < 0 or len(text) <= width:
        return text[:width] + ("…" if len(text) > width else "")
    start = max(0, i - (width - len(focus)) // 2)
    end = min(len(text), start + width)
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def import_transcript(db, actor: core.Actor, project, data: bytes, *, kind: str = "auto", filename: str = "transcript",
                      local_path: str | None = None, include_assistant: bool = False, use_ai: bool = False, cfg=None,
                      ai_extractor=None, max_bytes: int | None = None) -> dict:
    """Scan a transcript and add suggested decisions. Returns a summary.

    local_path is set only when the file stays on this machine (CLI imports); the source can
    then be re-verified later. Uploaded files are processed in memory and not kept.
    """
    core.require(db, actor, project, "import")
    if len(data) > (max_bytes or (cfg.max_upload_mb if cfg else 20) * 1024 * 1024):
        raise core.Invalid("The file is larger than the configured upload limit.")
    messages, info = parse(kind, data)
    kind = info["kind"]
    file_sha = hashlib.sha256(data).hexdigest()

    ai_used = False
    if use_ai:
        check_ai_allowed(db, actor, project, cfg)
        from . import ai
        extractor = ai_extractor or ai.extract_candidates
        cands = extractor(messages, model=cfg.ai_model if cfg else None, include_assistant=include_assistant)
        ai_used = True
        origin = "import_ai"
    else:
        cands = heuristic_candidates(messages, include_assistant=include_assistant)
        origin = "import_heuristic"

    if local_path:  # a session file on this computer: also note which skills the agent used
        from . import skills
        skills.record_uses(db, project["id"], skills.find_uses(data.splitlines()), skills.session_id(local_path))

    prior = [r["text"] for r in db.execute("SELECT text FROM decisions WHERE project_id=?", (project["id"],))]
    existing = {_norm(t) for t in prior}
    prior_words = [_content_words(t) for t in prior]  # near-duplicates of any existing decision, rejected ones included
    created, skipped, redactions = [], 0, set()
    label_kind = {"claude_code": "Claude Code transcript", "codex": "Codex transcript", "text": "Text conversation"}[kind]
    with core.tx(db):
        for c in cands:
            m = messages[c["message_index"]]
            text, found1 = redact(c["text"])
            words = _content_words(text)
            if _norm(text) in existing or len(text.strip()) < 8 or any(_near_duplicate(words, w) for w in prior_words):
                skipped += 1
                continue
            existing.add(_norm(text))
            prior_words.append(words)
            excerpt, found2 = redact(_excerpt(m.text, c["text"]))
            redactions.update(found1 + found2)
            sid = (m.meta.get("session_id") or info.get("session_id") or "")[:8]
            when = (m.meta.get("timestamp") or "")[:16].replace("T", " ")
            label = f"{label_kind} {filename}" + (f" (session {sid})" if sid else "") + f", line {m.line}, {m.role} message" + \
                    (f" at {when}" if when else "")
            locator = {"line": m.line, "role": m.role, "message_id": m.meta.get("uuid"), "session_id": m.meta.get("session_id"),
                       "file_sha256": file_sha, "filename": filename, "retained": bool(local_path)}
            if local_path:
                locator["path"] = os.path.abspath(local_path)
            did = core.create_decision(db, actor, project, text, status="suggested", origin=origin,
                                       note=("Suggested: " + c.get("why", "")).strip()[:500],
                                       source={"label": label, "kind": kind, "locator": locator, "excerpt": excerpt,
                                               "content_sha256": hashlib.sha256(m.text.encode()).hexdigest(),
                                               "verification": "verified" if local_path else "unverifiable",
                                               "verification_note": "Captured from the file at import." if local_path else
                                               "Uploaded file was not kept; the excerpt was captured at import."})
            created.append(did)
        db.execute("""INSERT INTO imports(org_id,project_id,kind,filename,file_sha256,imported_by,imported_at,messages_scanned,
                      candidates_created,ai_used) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                   (actor.org_id, project["id"], kind, filename[:200], file_sha, actor.user_id, core.now(), len(messages),
                    len(created), int(ai_used)))
        core.audit(db, actor, "import", "project", project["id"], kind=kind, messages=len(messages), created=len(created),
                   ai=ai_used)
    return {"kind": kind, "messages": len(messages), "created": created, "duplicates_skipped": skipped,
            "redacted": sorted(redactions), "ai_used": ai_used}


def check_ai_allowed(db, actor, project, cfg) -> None:
    """External AI needs all of: operator enabled it, an org owner consented, the project enabled it."""
    if not cfg or not cfg.ai_available:
        raise core.Forbidden("AI processing is turned off on this server (DL_AI_ENABLED is not set).")
    org = db.execute("SELECT ai_consent_at FROM orgs WHERE id=?", (actor.org_id,)).fetchone()
    if not org["ai_consent_at"]:
        raise core.Forbidden("An organization owner has not consented to sending conversation excerpts to an external AI provider.")
    if not project["ai_enabled"]:
        raise core.Forbidden("AI processing is turned off for this project.")


def find_local_transcripts(cwd: str, agent: str, limit: int = 20) -> list[dict]:
    """List transcripts for a working directory from the documented default locations. Reads file metadata only."""
    home = Path.home()
    results = []
    if agent == "claude_code":
        base = Path(os.environ.get("CLAUDE_CONFIG_DIR", home / ".claude")) / "projects"
        folder = base / re.sub(r"[^A-Za-z0-9]", "-", os.path.abspath(cwd))
        if folder.is_dir():
            results = [{"path": str(p), "modified": int(p.stat().st_mtime), "bytes": p.stat().st_size}
                       for p in folder.glob("*.jsonl")]
    elif agent == "codex":
        base = Path(os.environ.get("CODEX_HOME", home / ".codex")) / "sessions"
        if base.is_dir():
            for p in sorted(base.rglob("rollout-*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:500]:
                try:
                    with open(p, "rb") as f:
                        first = json.loads(f.readline() or b"{}")
                except (ValueError, OSError):
                    continue
                if os.path.abspath((first.get("payload") or {}).get("cwd") or "") == os.path.abspath(cwd):
                    results.append({"path": str(p), "modified": int(p.stat().st_mtime), "bytes": p.stat().st_size})
    results.sort(key=lambda r: -r["modified"])
    return results[:limit]


# ---------------------------------------------------------------- team servers: scan here, send only the candidates

def scan_for_server(data: bytes, *, kind: str = "auto", filename: str = "transcript") -> dict:
    """Find candidate decisions on this computer. The result is all a team server is sent: redacted sentences with a
    short redacted excerpt and a reference. The transcript itself never leaves the machine."""
    messages, info = parse(kind, data)
    items = []
    for c in heuristic_candidates(messages):
        m = messages[c["message_index"]]
        items.append({"text": redact(c["text"])[0], "excerpt": redact(_excerpt(m.text, c["text"]))[0], "line": m.line,
                      "role": m.role, "message_id": m.meta.get("uuid"),
                      "session_id": m.meta.get("session_id") or info.get("session_id"),
                      "at": (m.meta.get("timestamp") or "")[:16].replace("T", " "),
                      "content_sha256": hashlib.sha256(m.text.encode()).hexdigest()})
    return {"kind": info["kind"], "filename": filename[:120], "file_sha256": hashlib.sha256(data).hexdigest(),
            "messages": len(messages), "candidates": items}


def _s(v, n: int) -> str:
    return (v if isinstance(v, str) else "")[:n]


def add_remote_suggestions(db, actor: core.Actor, project, payload: dict) -> dict:
    """Server side of capture: store candidates a developer's computer found in a finished session.

    Only runs for projects with suggestions from sessions switched on. Text is redacted again here, so a
    modified client cannot store secrets the server would have removed."""
    core.require(db, actor, project, "import")
    if not project["auto_capture"] or project["archived_at"]:
        return {"status": "capture-off", "created": 0}
    kind = payload.get("kind") if payload.get("kind") in KINDS else "text"
    file_sha = _s(payload.get("file_sha256"), 64)
    if not re.fullmatch(r"[0-9a-f]{64}", file_sha):
        raise core.Invalid("file_sha256 is required.")
    if db.execute("SELECT 1 FROM imports WHERE project_id=? AND file_sha256=?", (project["id"], file_sha)).fetchone():
        return {"status": "unchanged", "created": 0}
    cands = payload.get("candidates")
    if not isinstance(cands, list):
        raise core.Invalid("candidates must be a list.")
    filename = Path(_s(payload.get("filename"), 120) or "session").name
    who = db.execute("SELECT name FROM users WHERE id=?", (actor.user_id,)).fetchone()
    label_kind = {"claude_code": "Claude Code session", "codex": "Codex session", "text": "Conversation"}[kind]
    prior = [r["text"] for r in db.execute("SELECT text FROM decisions WHERE project_id=?", (project["id"],))]
    existing = {_norm(t) for t in prior}
    prior_words = [_content_words(t) for t in prior]
    created, skipped = [], 0
    with core.tx(db):
        for c in cands[:MAX_CANDIDATES]:
            if not isinstance(c, dict):
                continue
            text = redact(_s(c.get("text"), 400))[0].strip()
            words = _content_words(text)
            if len(text) < 8 or _norm(text) in existing or any(_near_duplicate(words, w) for w in prior_words):
                skipped += 1
                continue
            existing.add(_norm(text))
            prior_words.append(words)
            line = c.get("line") if isinstance(c.get("line"), int) else None
            sid = _s(c.get("session_id"), 64)
            when = _s(c.get("at"), 16)
            label = (f"{label_kind} on {who['name'] if who else 'a member'}'s computer" + (f" (session {sid[:8]})" if sid else "")
                     + (f", line {line}" if line else "") + (f", {when}" if when else ""))
            did = core.create_decision(db, actor, project, text, status="suggested", origin="capture",
                                       note="Suggested from a finished agent session",
                                       source={"label": label, "kind": kind, "excerpt": redact(_s(c.get("excerpt"), 800))[0],
                                               "locator": {"line": line, "role": _s(c.get("role"), 20), "session_id": sid or None,
                                                           "message_id": _s(c.get("message_id"), 80) or None,
                                                           "file_sha256": file_sha, "filename": filename, "retained": False},
                                               "content_sha256": _s(c.get("content_sha256"), 64) or None,
                                               "verification": "unverifiable",
                                               "verification_note": "The conversation stayed on the developer's computer; "
                                                                    "only this excerpt was sent."})
            created.append(did)
        n = payload.get("messages") if isinstance(payload.get("messages"), int) else 0
        db.execute("""INSERT INTO imports(org_id,project_id,kind,filename,file_sha256,imported_by,imported_at,messages_scanned,
                      candidates_created,ai_used) VALUES (?,?,?,?,?,?,?,?,?,0)""",
                   (actor.org_id, project["id"], kind, filename, file_sha, actor.user_id, core.now(), n, len(created)))
        core.audit(db, actor, "capture", "project", project["id"], kind=kind, created=len(created))
    return {"status": "ok", "created": len(created), "duplicates_skipped": skipped}
