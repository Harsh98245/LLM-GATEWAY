"""Small statistics helpers: percentiles and bootstrap confidence intervals.

All resampling uses a fixed seed so a run's report is reproducible.
"""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Sequence

DEFAULT_SEED = 1234
DEFAULT_RESAMPLES = 2000


def mean(values: Sequence[float]) -> float:
    """Arithmetic mean (nan for an empty sequence)."""
    return sum(values) / len(values) if values else math.nan


def percentile(values: Sequence[float], q: float) -> float:
    """Linear-interpolated percentile, ``q`` in [0, 100]."""
    if not values:
        return math.nan
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * q / 100
    lo, hi = math.floor(pos), math.ceil(pos)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def bootstrap_ci(
    values: Sequence[float],
    stat: Callable[[Sequence[float]], float] = mean,
    *,
    confidence: float = 0.95,
    resamples: int = DEFAULT_RESAMPLES,
    seed: int = DEFAULT_SEED,
) -> tuple[float, float]:
    """Percentile bootstrap CI for ``stat`` over ``values``."""
    if len(values) < 2:
        v = stat(values) if values else math.nan
        return (v, v)
    rng = random.Random(seed)
    n = len(values)
    stats = sorted(stat([values[rng.randrange(n)] for _ in range(n)]) for _ in range(resamples))
    alpha = (1 - confidence) / 2
    return (percentile(stats, 100 * alpha), percentile(stats, 100 * (1 - alpha)))


def paired_bootstrap_diff(
    a: Sequence[float],
    b: Sequence[float],
    *,
    confidence: float = 0.95,
    resamples: int = DEFAULT_RESAMPLES,
    seed: int = DEFAULT_SEED,
) -> tuple[float, float, float, float]:
    """Mean of (b - a) over paired items with a bootstrap CI.

    Returns (diff, ci_low, ci_high, p_value). The p-value is the two-sided bootstrap share
    of resampled differences on the other side of zero.
    """
    if len(a) != len(b):
        raise ValueError("paired samples must have the same length")
    diffs = [y - x for x, y in zip(a, b, strict=True)]
    if not diffs:
        return (math.nan, math.nan, math.nan, math.nan)
    observed = mean(diffs)
    rng = random.Random(seed)
    n = len(diffs)
    boot = sorted(mean([diffs[rng.randrange(n)] for _ in range(n)]) for _ in range(resamples))
    alpha = (1 - confidence) / 2
    low, high = percentile(boot, 100 * alpha), percentile(boot, 100 * (1 - alpha))
    if all(d == 0 for d in diffs):
        p = 1.0
    else:
        below = sum(1 for x in boot if x <= 0) / resamples
        above = sum(1 for x in boot if x >= 0) / resamples
        p = min(1.0, 2 * min(below, above))
    return (observed, low, high, p)
