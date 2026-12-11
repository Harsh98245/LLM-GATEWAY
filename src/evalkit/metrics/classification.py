"""Classification metrics over (gold, predicted) label pairs."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence


def accuracy(gold: Sequence[str], pred: Sequence[str | None]) -> float:
    """Share of exact matches. A missing prediction (None) counts as wrong."""
    if not gold:
        return 0.0
    return sum(1 for g, p in zip(gold, pred, strict=True) if g == p) / len(gold)


def per_class_f1(gold: Sequence[str], pred: Sequence[str | None]) -> dict[str, float]:
    """F1 for every class that appears in ``gold``."""
    out: dict[str, float] = {}
    for label in sorted(set(gold)):
        tp = sum(1 for g, p in zip(gold, pred, strict=True) if g == label and p == label)
        fp = sum(1 for g, p in zip(gold, pred, strict=True) if g != label and p == label)
        fn = sum(1 for g, p in zip(gold, pred, strict=True) if g == label and p != label)
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        out[label] = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return out


def macro_f1(gold: Sequence[str], pred: Sequence[str | None]) -> float:
    """Unweighted mean of per-class F1 (classes taken from ``gold``)."""
    scores = per_class_f1(gold, pred)
    return sum(scores.values()) / len(scores) if scores else 0.0


def confusion_matrix(gold: Sequence[str], pred: Sequence[str | None]) -> dict[str, dict[str, int]]:
    """Nested counts: ``matrix[gold][predicted]`` (None becomes "<none>")."""
    counts = Counter((g, p or "<none>") for g, p in zip(gold, pred, strict=True))
    matrix: dict[str, dict[str, int]] = {}
    for (g, p), n in sorted(counts.items()):
        matrix.setdefault(g, {})[p] = n
    return matrix
