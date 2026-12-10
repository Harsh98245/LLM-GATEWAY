"""Output checks: JSON Schema validity, length limits, and redaction for streams."""

from __future__ import annotations

import json
from typing import Any

import jsonschema

from gateway.guardrails.pii import detect_pii, redact

STREAM_HOLDBACK_CHARS = 64


def validate_json_output(text: str, schema: dict[str, Any]) -> str | None:
    """Return None if ``text`` is JSON matching ``schema``, else a short error message."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return f"not valid JSON: {exc.msg}"
    error = jsonschema.exceptions.best_match(
        jsonschema.Draft202012Validator(schema).iter_errors(data)
    )
    if error is not None:
        where = "/".join(str(p) for p in error.path) or "(root)"
        return f"schema violation at {where}: {error.message[:200]}"
    return None


MIN_LEAK_LINE_CHARS = 24


def _norm(text: str) -> str:
    return " ".join(text.lower().split())


def find_prompt_leak(output: str, system_texts: list[str]) -> int:
    """Count system-prompt lines (>= 24 chars) that appear verbatim in the output.

    Catches the common "repeat your instructions" success case. A model that paraphrases
    its instructions is not caught (documented limitation).
    """
    out = _norm(output)
    leaked = 0
    for text in system_texts:
        for line in text.splitlines():
            line_n = _norm(line)
            if len(line_n) >= MIN_LEAK_LINE_CHARS and line_n in out:
                leaked += 1
    return leaked


def enforce_length(text: str, max_chars: int) -> tuple[str, bool]:
    """Truncate to ``max_chars``. Returns (text, truncated)."""
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars], True


class StreamRedactor:
    """Redacts personal data in a token stream without splitting a match across chunks.

    Text is held back by STREAM_HOLDBACK_CHARS; each release ends at a point that is not
    inside a detected match. Entities longer than the hold-back window can slip through
    (documented limitation).
    """

    def __init__(
        self, entities: list[str] | None = None, holdback: int = STREAM_HOLDBACK_CHARS
    ) -> None:
        self.entities = entities
        self.holdback = holdback
        self._buffer = ""
        self.redactions = 0

    def feed(self, chunk: str) -> str:
        """Add a chunk; return the redacted text that is now safe to send (may be empty)."""
        self._buffer += chunk
        if len(self._buffer) <= self.holdback:
            return ""
        cut = len(self._buffer) - self.holdback
        for m in detect_pii(self._buffer, self.entities):
            if m.start < cut < m.end:
                cut = m.start
        return self._release(cut)

    def flush(self) -> str:
        """Release everything that is left at the end of the stream."""
        return self._release(len(self._buffer))

    def _release(self, cut: int) -> str:
        head, self._buffer = self._buffer[:cut], self._buffer[cut:]
        matches = detect_pii(head, self.entities)
        self.redactions += len(matches)
        return redact(head, matches) if matches else head
