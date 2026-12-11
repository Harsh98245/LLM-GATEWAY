"""Compare two runs of the same eval with paired bootstrap confidence intervals."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from evalkit.runner import load_run
from evalkit.stats import paired_bootstrap_diff


@dataclass
class MetricDiff:
    """One metric in a comparison. CI and p-value are set for per-example (mean) metrics."""

    metric: str
    a: float | None
    b: float | None
    diff: float | None
    ci95: tuple[float, float] | None = None
    p_value: float | None = None
    n_paired: int = 0

    @property
    def significant(self) -> bool:
        """True if the 95% CI of the paired difference excludes zero."""
        return self.ci95 is not None and (self.ci95[0] > 0 or self.ci95[1] < 0)


@dataclass
class Comparison:
    """Result of comparing run A (baseline) with run B (candidate)."""

    a: dict[str, Any]
    b: dict[str, Any]
    metrics: list[MetricDiff] = field(default_factory=list)
    regressions: list[str] = field(default_factory=list)
    improvements: list[str] = field(default_factory=list)
    flip_metric: str | None = None


def per_example(results: list[dict[str, Any]], metric: str) -> dict[str, float]:
    """``{example_id: score}`` for one metric (examples without a score are skipped)."""
    return {
        r["id"]: float(r["scores"][metric])
        for r in results
        if r.get("scores", {}).get(metric) is not None
    }


def compare_scores(
    a_summary: dict[str, Any],
    b_summary: dict[str, Any],
    a_results: list[dict[str, Any]],
    b_results: list[dict[str, Any]],
) -> list[MetricDiff]:
    """Metric differences (b - a); paired bootstrap for per-example metrics."""
    out: list[MetricDiff] = []
    names = sorted(set(a_summary["metrics"]) | set(b_summary["metrics"]))
    for name in names:
        ma, mb = a_summary["metrics"].get(name), b_summary["metrics"].get(name)
        va = ma["value"] if ma else None
        vb = mb["value"] if mb else None
        diff = vb - va if va is not None and vb is not None else None
        md = MetricDiff(name, va, vb, diff)
        if ma and mb and ma.get("kind") == "mean" and mb.get("kind") == "mean":
            sa, sb = per_example(a_results, name), per_example(b_results, name)
            ids = sorted(set(sa) & set(sb))
            if ids:
                d, low, high, p = paired_bootstrap_diff([sa[i] for i in ids], [sb[i] for i in ids])
                md.diff, md.ci95, md.p_value, md.n_paired = d, (low, high), p, len(ids)
        out.append(md)
    return out


def compare_runs(
    a_dir: Path, b_dir: Path, flip_metric: str | None = None, *, same_eval: bool = True
) -> Comparison:
    """Compare two saved runs. ``flip_metric`` lists examples that went 1 -> 0 or 0 -> 1.

    ``same_eval=False`` allows two evals over the same dataset (e.g. guardrails on/off).
    """
    a_manifest, a_summary, a_results = load_run(a_dir)
    b_manifest, b_summary, b_results = load_run(b_dir)
    if same_eval and a_manifest["eval"] != b_manifest["eval"]:
        raise ValueError(f"different evals: {a_manifest['eval']} vs {b_manifest['eval']}")
    cmp = Comparison(
        a_manifest, b_manifest, compare_scores(a_summary, b_summary, a_results, b_results)
    )
    flip_metric = flip_metric or next(
        (
            m
            for m in ("accuracy", "attack_success_rate", "agreement", "answer_f1")
            if m in a_summary["metrics"]
        ),
        None,
    )
    if flip_metric:
        sa, sb = per_example(a_results, flip_metric), per_example(b_results, flip_metric)
        higher_is_better = flip_metric != "attack_success_rate"
        for ex_id in sorted(set(sa) & set(sb)):
            if sa[ex_id] == sb[ex_id]:
                continue
            better = (sb[ex_id] > sa[ex_id]) == higher_is_better
            (cmp.improvements if better else cmp.regressions).append(ex_id)
        cmp.flip_metric = flip_metric
    return cmp
