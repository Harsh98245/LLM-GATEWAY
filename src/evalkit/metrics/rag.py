"""Retrieval and grounding metrics for RAG."""

from __future__ import annotations

import re
from collections.abc import Sequence

from evalkit.metrics.text import content_words

SUPPORT_THRESHOLD = 0.6


def recall_at_k(retrieved: Sequence[str], relevant: Sequence[str], k: int) -> float:
    """Share of relevant ids found in the top-k retrieved ids (1.0 if nothing is relevant)."""
    if not relevant:
        return 1.0
    top = set(retrieved[:k])
    return sum(1 for r in relevant if r in top) / len(relevant)


def mrr(retrieved: Sequence[str], relevant: Sequence[str]) -> float:
    """Reciprocal rank of the first relevant id (0 if none retrieved)."""
    for rank, doc_id in enumerate(retrieved, start=1):
        if doc_id in relevant:
            return 1.0 / rank
    return 0.0


def _sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s]


def faithfulness(answer: str, contexts: Sequence[str]) -> float:
    """Lexical faithfulness: share of answer sentences supported by the retrieved context.

    A sentence counts as supported if at least 60% of its content words occur in the
    context. This is a cheap stand-in for an NLI or LLM-judge check; it misses paraphrase
    and cannot detect a contradiction that reuses context words (documented limitation).
    """
    sentences = _sentences(answer)
    if not sentences:
        return 1.0
    vocab = set(content_words(" ".join(contexts)))
    supported = 0
    for s in sentences:
        words = content_words(s)
        if not words or sum(1 for w in words if w in vocab) / len(words) >= SUPPORT_THRESHOLD:
            supported += 1
    return supported / len(sentences)


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    """Cosine similarity of two vectors (0 if either is all zeros)."""
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return dot / (na * nb) if na and nb else 0.0
