"""Conversation import, candidate detection, redaction, source references and verification."""
import hashlib
import json
import shutil
from types import SimpleNamespace

import pytest

from conftest import FIXTURES
from decision_ledger import ai, config, core, importers
from decision_ledger.redact import redact


def test_parse_claude_code_keeps_only_real_conversation_messages():
    msgs, info = importers.parse("auto", (FIXTURES / "claude_code_session.jsonl").read_bytes())
    assert info["kind"] == "claude_code"
    texts = [m.text for m in msgs]
    assert not any("tool output" in t for t in texts)          # tool results skipped
    assert not any("sidechain" in t for t in texts)            # subagent sidechains skipped
    assert not any("<system-reminder>" in t for t in texts)    # injected reminders stripped
    assert any("PostgreSQL 16" in t for t in texts)
    m = next(m for m in msgs if "PostgreSQL" in m.text)
    assert m.line == 2 and m.role == "user" and m.meta["uuid"] == "u1"


def test_parse_codex_skips_developer_and_environment_messages():
    msgs, info = importers.parse("auto", (FIXTURES / "codex_rollout.jsonl").read_bytes())
    assert info["kind"] == "codex" and info["session_id"] == "019a-codex-session"
    texts = [m.text for m in msgs]
    assert not any("AGENTS.md instructions" in t or "environment_context" in t or "permissions" in t for t in texts)
    assert {m.role for m in msgs} == {"user", "assistant"}


def test_parse_plain_text_roles():
    msgs, info = importers.parse("auto", (FIXTURES / "conversation.txt").read_bytes())
    assert info["kind"] == "text"
    assert [m.role for m in msgs] == ["user", "assistant", "user", "assistant"]
    assert msgs[2].line == 5


def test_heuristics_find_decisions_and_skip_questions():
    msgs, _ = importers.parse("claude_code", (FIXTURES / "claude_code_session.jsonl").read_bytes())
    texts = [c["text"] for c in importers.heuristic_candidates(msgs)]
    assert any("PostgreSQL 16" in t for t in texts)
    assert any("Never add an ORM" in t for t in texts)
    assert not any("status of the build" in t for t in texts)
    assert not any("sqitch" in t for t in texts)  # assistant messages off by default
    texts2 = [c["text"] for c in importers.heuristic_candidates(msgs, include_assistant=True)]
    assert any("sqitch" in t for t in texts2)


def test_sentence_split_keeps_abbreviations():
    s = importers._sentences("Payments must use test keys only, e.g. the sandbox ones. Next sentence here.")
    assert s[0].endswith("sandbox ones.")


def test_redaction_of_secrets_and_personal_data():
    text = ("key sk-ant-api03-abcdefghijklmnop and sk_test_51Habcdefghijklmnopqrstu, gh token ghp_abcdefghijklmnopqrstuvwxyz0123, "
            "AKIAABCDEFGHIJKLMNOP, password=hunter2hunter, Bearer abcdefghijklmnopqrstuvwxyz, mail bob@example.com, "
            "card 4242 4242 4242 4242, not a card 1234 5678 9012 3456, postgres://user:pw@db/x, "
            "-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----")
    out, found = redact(text)
    for secret in ("sk-ant-api03", "sk_test_51H", "ghp_abc", "AKIAABCD", "hunter2hunter", "abcdefghijklmnopqrstuvwxyz,", "bob@example.com",
                   "4242 4242 4242 4242", "user:pw", "MIIE"):
        assert secret not in out, secret
    assert "1234 5678 9012 3456" in out  # fails the Luhn check, so it is not a card number
    assert {"anthropic-key", "stripe-key", "github-token", "aws-access-key", "email", "card-number", "private-key"} <= set(found)


def test_import_creates_suggestions_with_references_and_redaction(db, local, tmp_path):
    a, p = local
    f = tmp_path / "s.jsonl"
    shutil.copy(FIXTURES / "claude_code_session.jsonl", f)
    r = importers.import_transcript(db, a, p, f.read_bytes(), filename="s.jsonl", local_path=str(f))
    assert r["kind"] == "claude_code" and len(r["created"]) >= 4
    assert {"email", "stripe-key"} <= set(r["redacted"])
    rows = core.list_decisions(db, a, p)
    assert all(row["status"] == "suggested" for row in rows)
    assert core.approved_for_context(db, p["id"]) == []
    all_text = json.dumps([core.get_decision(db, a, row["id"]) for row in rows], default=str)
    assert "sk_test_51H" not in all_text and "ops@example.com" not in all_text
    d = core.get_decision(db, a, next(row["id"] for row in rows if "PostgreSQL" in row["text"]))
    src = d["sources"][0]
    assert src["kind"] == "claude_code" and src["locator"]["line"] == 2 and src["locator"]["message_id"] == "u1"
    assert src["locator"]["path"] == str(f) and src["verification"] == "verified"
    assert "line 2" in src["label"] and "PostgreSQL 16" in src["excerpt"]
    # The full transcript is never stored.
    assert "What is the status of the build" not in all_text
    # Re-importing the same file adds no duplicates.
    r2 = importers.import_transcript(db, a, p, f.read_bytes(), filename="s.jsonl", local_path=str(f))
    assert r2["created"] == [] and r2["duplicates_skipped"] == len(r["created"])


def test_source_verification_states(db, local, tmp_path):
    a, p = local
    f = tmp_path / "s.jsonl"
    shutil.copy(FIXTURES / "claude_code_session.jsonl", f)
    importers.import_transcript(db, a, p, f.read_bytes(), filename="s.jsonl", local_path=str(f))
    did = next(r["id"] for r in core.list_decisions(db, a, p) if "PostgreSQL" in r["text"])
    sid = core.get_decision(db, a, did)["sources"][0]["id"]
    assert core.verify_source(db, a, sid)["verification"] == "verified"
    lines = f.read_text().splitlines()
    lines[1] = lines[1].replace("PostgreSQL 16", "MySQL 8")
    f.write_text("\n".join(lines) + "\n")
    assert core.verify_source(db, a, sid)["verification"] == "changed"
    f.unlink()
    assert core.verify_source(db, a, sid)["verification"] == "unavailable"
    manual = core.create_decision(db, a, p, "Manual", source={"label": "hallway chat"})
    msrc = core.get_decision(db, a, manual)["sources"][0]
    assert msrc["verification"] == "unverifiable"
    assert core.verify_source(db, a, msrc["id"])["verification"] == "unverifiable"


def test_uploaded_file_is_not_retained_and_marked_unverifiable(db, local):
    a, p = local
    importers.import_transcript(db, a, p, (FIXTURES / "codex_rollout.jsonl").read_bytes(), filename="rollout.jsonl")
    d = core.get_decision(db, a, core.list_decisions(db, a, p)[0]["id"])
    s = d["sources"][0]
    assert s["locator"]["retained"] is False and "path" not in s["locator"]
    assert s["verification"] == "unverifiable"
    assert core.verify_source(db, a, s["id"])["verification"] == "unverifiable"
    assert s["locator"]["file_sha256"] == hashlib.sha256((FIXTURES / "codex_rollout.jsonl").read_bytes()).hexdigest()


def test_text_transcript_verification(db, local, tmp_path):
    a, p = local
    f = tmp_path / "c.txt"
    shutil.copy(FIXTURES / "conversation.txt", f)
    importers.import_transcript(db, a, p, f.read_bytes(), filename="c.txt", local_path=str(f))
    d = core.get_decision(db, a, core.list_decisions(db, a, p)[0]["id"])
    assert core.verify_source(db, a, d["sources"][0]["id"])["verification"] == "verified"


def test_upload_size_limit(db, local):
    a, p = local
    cfg = config.load(max_upload_mb=1)
    with pytest.raises(core.Invalid):
        importers.import_transcript(db, a, p, b"x" * (1024 * 1024 + 1), cfg=cfg)


def test_ai_requires_server_switch_owner_consent_and_project_opt_in(db, local):
    a, p = local
    data = (FIXTURES / "conversation.txt").read_bytes()
    calls = []

    def stub(messages, **kw):
        calls.append(messages)
        return [{"message_index": 2, "text": "Release notes use British English", "score": 5, "why": "AI"}]

    off = config.load(ai_available=False)
    on = config.load(ai_available=True)
    with pytest.raises(core.Forbidden, match="turned off on this server"):
        importers.import_transcript(db, a, p, data, use_ai=True, cfg=off, ai_extractor=stub)
    with pytest.raises(core.Forbidden, match="consented"):
        importers.import_transcript(db, a, p, data, use_ai=True, cfg=on, ai_extractor=stub)
    db.execute("UPDATE orgs SET ai_consent_at=1 WHERE id=?", (a.org_id,))
    with pytest.raises(core.Forbidden, match="this project"):
        importers.import_transcript(db, a, p, data, use_ai=True, cfg=on, ai_extractor=stub)
    assert calls == []  # nothing was sent anywhere
    core.update_project_settings(db, a, p, ai_enabled=1)
    p = core.get_project(db, a, p["id"])
    r = importers.import_transcript(db, a, p, data, use_ai=True, cfg=on, ai_extractor=stub)
    assert r["ai_used"] and len(calls) == 1
    row = db.execute("SELECT origin,status FROM decisions WHERE id=?", (r["created"][0],)).fetchone()
    assert tuple(row) == ("import_ai", "suggested")


def test_project_ai_cannot_be_enabled_without_consent(db, local):
    a, p = local
    with pytest.raises(core.Forbidden):
        core.update_project_settings(db, a, p, ai_enabled=1)


def test_ai_extractor_sends_only_redacted_text_and_maps_message_numbers():
    msgs, _ = importers.parse("claude_code", (FIXTURES / "claude_code_session.jsonl").read_bytes())
    sent = {}

    class Messages:
        def create(self, **kw):
            sent.update(kw)
            body = json.dumps({"decisions": [{"message": 1, "decision": "Use PostgreSQL 16", "why": "stated"},
                                             {"message": 99, "decision": "bogus", "why": "x"}]})
            return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=body)])

    out = ai.extract_candidates(msgs, model="claude-opus-5-5", client=SimpleNamespace(messages=Messages()))
    prompt = sent["messages"][0]["content"]
    assert "sk_test_51H" not in prompt and "ops@example.com" not in prompt
    assert "Okay, plain SQL" not in prompt  # assistant messages excluded by default
    assert sent["output_config"]["format"]["type"] == "json_schema" and sent["model"] == "claude-opus-5-5"
    assert len(out) == 1 and msgs[out[0]["message_index"]].text.startswith("Let's build")


def test_find_local_transcripts(tmp_path, monkeypatch):
    home = tmp_path / "home"
    proj = tmp_path / "work" / "shop"
    proj.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    cdir = home / ".claude" / "projects" / str(proj).replace("/", "-").replace("_", "-").replace(".", "-")
    cdir.mkdir(parents=True)
    (cdir / "abc.jsonl").write_text("{}\n")
    xdir = home / ".codex" / "sessions" / "2026" / "12" / "01"
    xdir.mkdir(parents=True)
    (xdir / "rollout-1.jsonl").write_text(json.dumps({"type": "session_meta", "payload": {"cwd": str(proj)}}) + "\n")
    (xdir / "rollout-2.jsonl").write_text(json.dumps({"type": "session_meta", "payload": {"cwd": "/elsewhere"}}) + "\n")
    assert len(importers.find_local_transcripts(str(proj), "claude_code")) == 1
    found = importers.find_local_transcripts(str(proj), "codex")
    assert [f["path"].endswith("rollout-1.jsonl") for f in found] == [True]


def test_filters_drop_vague_questions_complaints_and_keep_real_decisions():
    from decision_ledger.importers import reject_reason
    noise = ["Actually, just do not delete.", "Don't ask me anything.", "there should not even be an option anywhere.",
             "But don't push that part, right?", "No, keep it.", "Don't do that again.",
             "I never even asked you to copy the login, only the connections to the AI platforms.",
             "they ask for a company email that i don't have", "I don't understand why you still show the API on the page.",
             "100x pipeline.** Stages 0 Open → 1 Core → 2 Build → 3 Depth"]
    keep = ["Never commit secrets.", "Always use pnpm, never npm.", "We will deploy on Fridays only.",
            "Remember to run the migrations before deploying.", "Use PostgreSQL 16 for the main database from now on.",
            "Plan descriptions must not show credit amounts."]
    assert [s for s in noise if not reject_reason(s)] == []
    assert [s for s in keep if reject_reason(s)] == []


def test_compaction_summaries_pasted_documents_and_near_duplicates_are_skipped():
    lines = [
        {"type": "user", "uuid": "a", "message": {"role": "user", "content": "From now on we always use pnpm instead of npm."}},
        {"type": "user", "uuid": "b", "isCompactSummary": True, "message": {"role": "user", "content":
            "This session is being continued from a previous conversation. The user decided to never use Redis for caching."}},
        {"type": "user", "uuid": "c", "message": {"role": "user", "content": "# Spec\n" + "\n".join(
            f"- Rule {i}: the service must never call the payments API number {i} directly." for i in range(40))}},
        {"type": "user", "uuid": "d", "message": {"role": "user", "content": "Remember: always use pnpm instead of npm."}},
    ]
    data = "\n".join(json.dumps(l) for l in lines).encode()
    msgs, _ = importers.parse("claude_code", data)
    assert [m.meta["uuid"] for m in msgs] == ["a", "c", "d"]  # the compaction summary is not the user's words
    cands = importers.heuristic_candidates(msgs)
    assert len(cands) == 1 and "pnpm instead of npm" in cands[0]["text"]  # one of the two near-duplicates
    assert importers.heuristic_candidates(msgs, existing=["Always use pnpm instead of npm."]) == []
