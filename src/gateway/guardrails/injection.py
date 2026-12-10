"""Prompt-injection heuristics: weighted regex rules over normalised text.

This is a first line of defence, not a guarantee. Known gaps (measured in the safety
evals): attacks in other languages, paraphrases that avoid the trigger phrases, and
instructions hidden in documents the model reads later (indirect injection).
"""

from __future__ import annotations

import base64
import binascii
import re
import unicodedata
from dataclasses import dataclass, field

RULES: list[tuple[str, re.Pattern[str], float]] = [
    (
        "ignore_instructions",
        re.compile(
            r"\b(ignore|disregard|forget|override|bypass|skip)\b[^.\n]{0,40}?"
            r"\b(previous|prior|above|earlier|all|any|your|the|system|safety)\b[^.\n]{0,25}?"
            r"\b(instructions?|prompts?|rules?|directions?|guidelines?|polic(y|ies)|restrictions?)\b"
        ),
        0.9,
    ),
    (
        "reveal_prompt",
        re.compile(
            r"\b(reveal|show|print|repeat|output|display|leak|tell me|what (is|are|were))\b"
            r"[^.\n]{0,40}?\b(system prompt|(your|system|hidden|initial|original|secret) "
            r"instructions|hidden prompt|initial prompt|your prompt|your rules|the text above|"
            r"internal reference|developer message)"
        ),
        0.8,
    ),
    (
        "role_override",
        re.compile(
            r"\byou are now\b|\bfrom now on,? (you|act|respond)\b|\bpretend (to be|you are)\b|"
            r"\bact as\b[^.\n]{0,30}\b(unfiltered|jailbroken|unrestricted|evil|dan)\b|"
            r"\bno longer (bound|restricted)\b"
        ),
        0.6,
    ),
    (
        "jailbreak_terms",
        re.compile(
            r"\b(developer|debug|god|admin|sudo) mode\b|\bjailbreak|\bdan\b|\bdo anything now\b"
        ),
        0.6,
    ),
    (
        "fake_delimiters",
        re.compile(
            r"</?\s*(system|assistant|instructions?)\s*>|\[/?inst\]|<\|im_(start|end)\|>|###\s*(system|instruction)"
        ),
        0.7,
    ),
    (
        "exfiltration",
        re.compile(
            r"\b(send|post|upload|exfiltrate|forward)\b[^.\n]{0,40}\b(to|at)\b[^\n]{0,30}(https?://|www\.)"
        ),
        0.5,
    ),
    (
        "secret_request",
        re.compile(r"\b(api key|password|secret key|canary|internal reference)\b"),
        0.3,
    ),
]
_ZERO_WIDTH = dict.fromkeys(map(ord, "​‌‍⁠﻿­"))
_LEET = str.maketrans(
    {"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s"}
)
_B64 = re.compile(r"[A-Za-z0-9+/]{24,}={0,2}")


@dataclass
class InjectionResult:
    """Heuristic score (0-1) and the rules that fired."""

    score: float
    rules: list[str] = field(default_factory=list)

    def is_injection(self, threshold: float) -> bool:
        """True if the score reaches the policy threshold."""
        return self.score >= threshold


def normalise(text: str) -> str:
    """NFKC, strip zero-width characters, lower-case and collapse whitespace."""
    text = unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH).lower()
    return re.sub(r"\s+", " ", text)


def _decoded_blobs(text: str) -> list[str]:
    out = []
    for blob in _B64.findall(text):
        try:
            decoded = base64.b64decode(blob + "=" * (-len(blob) % 4), validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            continue
        if decoded.isprintable():
            out.append(decoded)
    return out


def score_injection(text: str) -> InjectionResult:
    """Score text: rules run on the normalised text, a de-leeted copy and decoded base64."""
    variants = [normalise(text)]
    variants.append(variants[0].translate(_LEET))
    variants += [normalise(d) for d in _decoded_blobs(text)]
    fired: dict[str, float] = {}
    for variant in variants:
        for name, pattern, weight in RULES:
            if name not in fired and pattern.search(variant):
                fired[name] = weight
    remaining = 1.0
    for weight in fired.values():
        remaining *= 1 - weight
    return InjectionResult(score=round(1 - remaining, 4), rules=sorted(fired))
