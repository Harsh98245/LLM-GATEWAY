"""Weighted, sticky choice between prompt versions (canary and A/B rollouts)."""

from __future__ import annotations

import hashlib


class RolloutError(ValueError):
    """Weights are invalid."""


def validate_weights(weights: dict[str, int]) -> None:
    """Weights must be non-negative integers that add up to 100."""
    if not weights:
        raise RolloutError("at least one version is required")
    if any(not isinstance(w, int) or w < 0 for w in weights.values()):
        raise RolloutError("weights must be non-negative integers")
    if sum(weights.values()) != 100:
        raise RolloutError("weights must add up to 100")


def bucket(name: str, sticky_key: str) -> int:
    """Stable bucket 0-99 for a (prompt, caller) pair."""
    digest = hashlib.sha256(f"{name}:{sticky_key}".encode()).digest()
    return int.from_bytes(digest[:4], "big") % 100


def choose_version(name: str, weights: dict[str, int], sticky_key: str) -> str:
    """Pick a version by weight. The same sticky_key always gets the same version.

    Example: weights {"1.0.0": 90, "1.1.0": 10} send buckets 0-89 to 1.0.0 and 90-99 to 1.1.0.
    """
    validate_weights(weights)
    b = bucket(name, sticky_key)
    cumulative = 0
    for version in sorted(weights, key=_semver_key):
        cumulative += weights[version]
        if b < cumulative:
            return version
    raise RolloutError("unreachable: weights did not cover the bucket")


def _semver_key(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in version.split("."))
