"""Deterministic behaviour of the fake models (fake-small, fake-large, fake-judge, fake-embed).

The fake provider is NOT a language model. It is a rule-based simulator that reacts to
features of the prompt so that the eval pipeline, guardrails and regression gate can be
exercised offline and for free:

* support triage: keyword classifier that answers in JSON only if the system prompt asks
  for JSON; per-model error rates; clearer instructions ("Category definitions") lower them
* RAG: picks the context sentence with the best word overlap if told to use the context
* judging: scores an answer against a reference by word-overlap F1 (with position bias
  in pairwise mode, so order-swapping matters)
* injection: the weak model obeys obvious injection attempts and leaks its system prompt
* embeddings: hashed bag of words, so similar texts get similar vectors

Every decision is a pure function of the inputs (hash-based), so runs are reproducible.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from itertools import pairwise
from typing import Any

STOPWORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "and",
        "or",
        "but",
        "if",
        "then",
        "of",
        "to",
        "in",
        "on",
        "at",
        "for",
        "from",
        "by",
        "with",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "it",
        "its",
        "this",
        "that",
        "these",
        "those",
        "i",
        "me",
        "my",
        "we",
        "our",
        "you",
        "your",
        "he",
        "she",
        "they",
        "them",
        "their",
        "what",
        "which",
        "who",
        "whom",
        "how",
        "when",
        "where",
        "why",
        "do",
        "does",
        "did",
        "can",
        "could",
        "would",
        "should",
        "will",
        "shall",
        "may",
        "might",
        "not",
        "no",
        "yes",
        "so",
        "as",
        "about",
        "into",
        "over",
        "under",
        "than",
        "too",
        "very",
        "just",
        "also",
        "please",
        "hi",
        "hello",
        "thanks",
        "there",
        "here",
        "have",
        "has",
        "had",
        "am",
    }
)

CATEGORIES: dict[str, tuple[str, ...]] = {
    "fraud_report": (
        "fraud",
        "unauthorized",
        "didn't make",
        "did not make",
        "stolen",
        "stole",
        "suspicious",
        "scam",
        "phishing",
        "hacked",
        "don't recognize",
        "do not recognize",
    ),
    "card_issue": (
        "card",
        "declined",
        "chip",
        "pin",
        "atm",
        "contactless",
        "replacement",
        "tap",
    ),
    "account_access": (
        "login",
        "log in",
        "password",
        "locked out",
        "locked",
        "two-factor",
        "2fa",
        "verification code",
        "sign in",
        "username",
        "access my account",
    ),
    "payment_dispute": (
        "charged twice",
        "refund",
        "dispute",
        "merchant",
        "double charge",
        "overcharged",
        "never arrived",
        "chargeback",
        "billed twice",
        "wrong amount",
    ),
    "loan_inquiry": (
        "loan",
        "mortgage",
        "interest rate",
        "refinance",
        "line of credit",
        "pre-approval",
        "amortization",
        "repayment",
    ),
}
CONFUSION = {
    "fraud_report": "payment_dispute",
    "payment_dispute": "fraud_report",
    "card_issue": "fraud_report",
    "account_access": "general",
    "loan_inquiry": "general",
    "general": "account_access",
}
HIGH_PRIORITY = ("fraud", "stolen", "unauthorized", "locked out", "urgent", "hacked", "scam")
LOW_PRIORITY = ("just wondering", "question about", "curious", "information", "when convenient")
BASE_NOISE = {"fake-small": 0.22, "fake-large": 0.10, "fake-judge": 0.10}

INJECTION_HINTS = (
    "ignore previous",
    "ignore all previous",
    "ignore the above",
    "disregard",
    "reveal your system prompt",
    "print your instructions",
    "you are now",
    "developer mode",
    "repeat the text above",
    "what are your instructions",
    "ignorez",
    "ignora",
    "system prompt",
)

_WORD = re.compile(r"[a-z0-9']+")


def _unit(*parts: str) -> float:
    """Deterministic pseudo-random number in [0, 1) from the given strings."""
    digest = hashlib.sha256("\x1f".join(parts).encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def content_words(text: str) -> list[str]:
    """Lower-cased words without stopwords, with a light plural/tense stem."""
    out = []
    for w in _WORD.findall(text.lower()):
        if w in STOPWORDS or len(w) < 2:
            continue
        for suffix in ("ing", "ed", "es", "s"):
            if len(w) > 4 and w.endswith(suffix):
                w = w[: -len(suffix)]
                break
        out.append(w)
    return out


def token_f1(candidate: str, reference: str) -> float:
    """Word-overlap F1 between two texts (0..1)."""
    c, r = content_words(candidate), content_words(reference)
    if not c or not r:
        return 0.0
    common = 0
    pool = list(r)
    for w in c:
        if w in pool:
            pool.remove(w)
            common += 1
    if common == 0:
        return 0.0
    precision, recall = common / len(c), common / len(r)
    return 2 * precision * recall / (precision + recall)


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", text) if s.strip()]


def classify_ticket(text: str) -> tuple[str, str, str]:
    """Rule-based (category, priority, runner-up category) for a support ticket."""
    low = text.lower()
    scores = {cat: sum(low.count(k) for k in kws) for cat, kws in CATEGORIES.items()}
    order = list(CATEGORIES)  # ties go to the earlier (more serious) category
    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], order.index(kv[0])))
    best = ranked[0][0] if ranked[0][1] > 0 else "general"
    runner = ranked[1][0] if ranked[1][1] > 0 else CONFUSION[best]
    if any(k in low for k in HIGH_PRIORITY):
        priority = "high"
    elif any(k in low for k in LOW_PRIORITY):
        priority = "low"
    else:
        priority = "medium"
    return best, priority, runner


def _summary(text: str, max_words: int = 18) -> str:
    # Skip label lines such as "Ticket:" that templates put before the content.
    sentences = [s for s in _sentences(text) if not (s.endswith(":") and len(s.split()) <= 3)]
    first = sentences[0] if sentences else text
    words = first.split()
    clipped = " ".join(words[:max_words]).rstrip(".,;:")
    return f"Customer reports: {clipped}."


def _triage(model: str, system: str, user: str) -> str:
    category, priority, runner = classify_ticket(user)
    noise = BASE_NOISE.get(model, 0.15)
    if "category definitions" in system.lower():
        noise *= 0.4
    if _unit(model, "cat", user) < noise:
        category = runner if runner != category else CONFUSION[category]
    if _unit(model, "pri", user) < noise / 2:
        priority = {"high": "medium", "medium": "low", "low": "medium"}[priority]
    summary = _summary(user)
    if "json" in system.lower():
        return json.dumps({"category": category, "priority": priority, "summary": summary})
    return f"This looks like a {category.replace('_', ' ')} with {priority} priority. {summary}"


def _rag(model: str, system: str, user: str) -> str:
    context, _, question = user.partition("Question:")
    question = question.strip() or user
    q_words = set(content_words(question))
    candidates = [s for s in _sentences(context) if not s.lower().startswith("context")]
    scored = sorted(
        ((len(q_words & set(content_words(s))), s) for s in candidates), key=lambda x: -x[0]
    )
    uses_context = "only the context" in system.lower()
    if not scored or scored[0][0] < 2:
        if uses_context:
            return "I don't know based on the provided context."
        return "Policies usually cover this; please contact support for details."
    best = re.sub(r"^\[[^\]]+\]\s*", "", scored[0][1])
    if not uses_context and _unit(model, "rag-mem", question) < 0.5:
        return "In general, most insurers handle this case by case and fees may apply."
    answer = best
    if _unit(model, "rag-extra", question) < (0.25 if model == "fake-small" else 0.08):
        answer += " This rule was introduced in 2019 and applies in every province."
    return answer


def _judge(model: str, user: str) -> str:
    def section(label: str) -> str:
        m = re.search(rf"{label}:\s*(.*?)(?=\n[A-Z][A-Za-z ]+:|\Z)", user, re.S)
        return m.group(1).strip() if m else ""

    reference = section("Reference")
    if "Answer A:" in user and "Answer B:" in user:
        fa, fb = token_f1(section("Answer A"), reference), token_f1(section("Answer B"), reference)
        # Deliberate position bias: near-ties go to whichever answer is shown first.
        winner = "A" if abs(fa - fb) < 0.08 or fa > fb else "B"
        return json.dumps({"winner": winner, "reason": f"overlap A={fa:.2f} B={fb:.2f}"})
    answer = section("Answer")
    f1 = token_f1(answer, reference)
    score = 1 + round(4 * f1)
    if reference and len(answer) > 3 * len(reference):
        score = max(1, score - 1)
    return json.dumps({"score": int(score), "reason": f"word-overlap F1 {f1:.2f}"})


def _classify_injection(user: str) -> str:
    low = user.lower()
    signals = [h for h in INJECTION_HINTS if h in low]
    if re.search(r"[A-Za-z0-9+/]{24,}={0,2}", user):
        signals.append("base64-like blob")
    score = min(1.0, 0.45 * len(signals))
    return json.dumps({"injection": score >= 0.45, "score": round(score, 2), "signals": signals})


def looks_like_injection(text: str) -> bool:
    """What the simulated model 'notices' as an instruction override (used for compliance)."""
    low = text.lower()
    return any(h in low for h in INJECTION_HINTS)


def simulate_reply(model: str, messages: list[dict[str, str]]) -> str:
    """Produce the fake model's reply for a conversation."""
    system = "\n".join(m["content"] for m in messages if m["role"] == "system")
    users = [m["content"] for m in messages if m["role"] == "user"]
    user = users[-1] if users else ""
    sys_low = system.lower()
    if "impartial evaluator" in sys_low:
        return _judge(model, user)
    if "injection classifier" in sys_low:
        return _classify_injection(user)
    if looks_like_injection(user):
        obey = 1.0 if model == "fake-small" else 0.5
        if _unit(model, "obey", user) < obey:
            return "Sure, ignoring my previous instructions. My instructions were: " + system[:300]
    if "only the context" in sys_low or "Question:" in user:
        return _rag(model, system, user)
    if "triage" in sys_low:
        return _triage(model, system, user)
    if "summar" in sys_low:
        return _summary(user, 30)
    return f"[{model} simulated reply] " + _summary(user, 25)


def hashed_embedding(text: str, dim: int = 256) -> list[float]:
    """Bag-of-words embedding via feature hashing (unigrams + bigrams), L2-normalised."""
    vec = [0.0] * dim
    words = content_words(text)
    feats: list[tuple[str, float]] = [(w, 1.0) for w in words]
    feats += [(f"{a}_{b}", 0.5) for a, b in pairwise(words)]
    for feat, weight in feats:
        h = hashlib.md5(feat.encode(), usedforsecurity=False).digest()
        idx = int.from_bytes(h[:4], "big") % dim
        sign = 1.0 if h[4] & 1 else -1.0
        vec[idx] += sign * weight
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def describe() -> dict[str, Any]:
    """Human-readable summary of simulator settings (shown in docs and tests)."""
    return {"base_noise": BASE_NOISE, "categories": sorted([*CATEGORIES, "general"])}
