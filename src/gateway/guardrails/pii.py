"""Personal-data detection and redaction (regex + checksums; Presidio optional).

Entities:
* email
* phone            North American formats
* credit_card      13-19 digits that pass the Luhn check
* sin              9-digit Canadian SIN format that passes the Luhn check
* account_number   this project's synthetic ids: ACCT-######## / CUST-######

All test data in this repository is synthetic.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

logger = logging.getLogger("gateway.guardrails.pii")

PATTERNS: dict[str, re.Pattern[str]] = {
    # (?<![\w-]) / (?![\w-]): digits glued to letters (ids, hashes) are not personal data.
    "credit_card": re.compile(r"(?<![\w-])(?:\d[ -]?){12,18}\d(?![\w-])"),
    "sin": re.compile(r"(?<![\w-])\d{3}[ -]?\d{3}[ -]?\d{3}(?![\w-])"),
    "phone": re.compile(
        r"(?<![\w-])(?:\+?1[ .-]?)?(?:\(\d{3}\)|\d{3})[ .-]?\d{3}[ .-]?\d{4}(?![\w-])"
    ),
    "email": re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    "account_number": re.compile(r"\b(?:ACCT|CUST)-\d{6,10}\b", re.IGNORECASE),
}
# Earlier entities win when matches overlap (a card number also looks like a phone number).
PRIORITY = ["credit_card", "sin", "email", "account_number", "phone"]


@dataclass(frozen=True)
class PiiMatch:
    """One detected entity: its type and character span."""

    entity: str
    start: int
    end: int


def luhn_valid(digits: str) -> bool:
    """Luhn checksum, used by card numbers and SINs. '4111111111111111' -> True."""
    if not digits.isdigit():
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _accept(entity: str, text: str) -> bool:
    digits = re.sub(r"\D", "", text)
    if entity == "credit_card":
        return 13 <= len(digits) <= 19 and luhn_valid(digits)
    if entity == "sin":
        return len(digits) == 9 and digits[0] not in "08" and luhn_valid(digits)
    if entity == "phone":
        return len(digits) in (10, 11)
    return True


def detect_pii(text: str, entities: list[str] | None = None) -> list[PiiMatch]:
    """Find personal data in text. Overlapping matches keep the higher-priority entity."""
    wanted = [e for e in PRIORITY if entities is None or e in entities]
    found: list[PiiMatch] = []
    for entity in wanted:
        for m in PATTERNS[entity].finditer(text):
            if not _accept(entity, m.group(0)):
                continue
            if any(m.start() < f.end and f.start < m.end() for f in found):
                continue
            found.append(PiiMatch(entity, m.start(), m.end()))
    return sorted(found, key=lambda f: f.start)


def redact(text: str, matches: list[PiiMatch]) -> str:
    """Replace each match with a placeholder such as [REDACTED_EMAIL]."""
    out, last = [], 0
    for m in sorted(matches, key=lambda f: f.start):
        out.append(text[last : m.start])
        out.append(f"[REDACTED_{m.entity.upper()}]")
        last = m.end
    out.append(text[last:])
    return "".join(out)


def redact_text(text: str, entities: list[str] | None = None) -> tuple[str, list[PiiMatch]]:
    """Detect and redact in one step. Returns (redacted_text, matches)."""
    matches = detect_pii(text, entities)
    return (redact(text, matches) if matches else text), matches


class PresidioDetector:
    """Optional extra detector (``pip install llm-gateway[presidio]``); names, addresses, etc."""

    def __init__(self) -> None:
        from presidio_analyzer import AnalyzerEngine

        self._engine = AnalyzerEngine()

    def detect(self, text: str) -> list[PiiMatch]:
        """Run Presidio's English analyzer and map results to PiiMatch."""
        results = self._engine.analyze(text=text, language="en")
        return [PiiMatch(r.entity_type.lower(), r.start, r.end) for r in results]


def presidio_or_none() -> PresidioDetector | None:
    """Return a Presidio detector if the optional dependency is installed."""
    try:
        return PresidioDetector()
    except Exception:  # optional dependency missing or model not downloaded
        logger.warning("Presidio requested but unavailable; using regex detection only")
        return None
