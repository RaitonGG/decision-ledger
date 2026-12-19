"""Optional AI candidate extraction with the Claude API.

Off by default. It runs only when the operator sets DL_AI_ENABLED=1, an organization owner
records consent, the project enables it, and the person importing ticks the AI option.
Only redacted message text is sent. Requires `pip install anthropic` and Claude API
credentials (ANTHROPIC_API_KEY, or a profile from `ant auth login`).

This module has not been exercised against the live API by the project's tests (no
credentials were available); tests cover the request shape with a stub client.
"""
from __future__ import annotations

import json

from .redact import redact

SYSTEM = (
    "You read a software-project conversation between a person and a coding agent and list statements "
    "that record a project decision or a correction the person made (for example a technology choice, a rule "
    "to follow, or something the agent must stop doing). Only list what the conversation actually states. "
    "Write each decision as one short factual sentence. Reference the message number it came from. "
    "Return an empty list when there are none."
)

SCHEMA = {
    "type": "object",
    "properties": {
        "decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "message": {"type": "integer"},
                    "decision": {"type": "string"},
                    "why": {"type": "string"},
                },
                "required": ["message", "decision", "why"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["decisions"],
    "additionalProperties": False,
}

MAX_CHARS = 150_000


def build_prompt(messages, include_assistant: bool) -> tuple[str, dict[int, int]]:
    lines, index, total = [], {}, 0
    n = 0
    for i, m in enumerate(messages):
        if m.role == "assistant" and not include_assistant:
            continue
        text, _ = redact(m.text)
        text = text[:4000]
        if total + len(text) > MAX_CHARS:
            break
        n += 1
        index[n] = i
        lines.append(f"[{n}] {m.role}: {text}")
        total += len(text)
    return "\n\n".join(lines), index


def extract_candidates(messages, *, model: str | None = None, include_assistant: bool = False, client=None) -> list[dict]:
    prompt, index = build_prompt(messages, include_assistant)
    if not prompt:
        return []
    if client is None:
        try:
            import anthropic
        except ImportError as e:  # pragma: no cover - depends on optional install
            raise RuntimeError("AI processing needs the 'anthropic' package: pip install 'decision-ledger[ai]'") from e
        client = anthropic.Anthropic()
    response = client.messages.create(
        model=model or "claude-opus-5-5",
        max_tokens=16000,
        system=SYSTEM,
        messages=[{"role": "user", "content": f"Conversation:\n\n{prompt}"}],
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
    )
    if getattr(response, "stop_reason", None) == "refusal":
        return []
    text = next((b.text for b in response.content if getattr(b, "type", None) == "text"), "{}")
    data = json.loads(text)
    out = []
    for d in data.get("decisions", []):
        i = index.get(int(d.get("message", -1)))
        if i is None or not str(d.get("decision", "")).strip():
            continue
        out.append({"message_index": i, "text": d["decision"].strip()[:1000], "score": 5,
                    "why": ("AI suggestion: " + d.get("why", "")).strip()[:500]})
    return out
