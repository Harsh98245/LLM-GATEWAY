"""Regression gate: check a run against absolute thresholds and a stored baseline.

Baselines live in ``evals/baselines/<eval>.json`` and hold the metric values and the
per-example scores of the run they were taken from, so the gate can report a paired
confidence interval for every drop it flags. A rule with ``severity: warn`` is reported
but never fails the gate (used for latency, which is noisy).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from evalkit.compare import per_example
from evalkit.definitions import REPO_ROOT, EvalDefinition, GateRule
from evalkit.runner import load_run, write_json
from evalkit.stats import paired_bootstrap_diff

BASELINES_DIR = REPO_ROOT / "evals" / "baselines"
Status = Literal["pass", "fail", "warn"]


@dataclass
class Check:
    """One rule applied to one metric."""

    metric: str
    rule: str
    status: Status
    value: float | None
    threshold: float | None
    baseline: float | None = None
    message: str = ""
    diff_ci95: tuple[float, float] | None = None


@dataclass
class GateResult:
    """All checks for a run; ``passed`` is False if any fail-severity check failed."""

    eval: str
    run_id: str
    baseline_run_id: str | None
    checks: list[Check] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        """True when no check failed (warnings allowed)."""
        return all(c.status != "fail" for c in self.checks)


def baseline_path(eval_name: str) -> Path:
    """Where the baseline for an eval is stored."""
    return BASELINES_DIR / f"{eval_name}.json"


def save_baseline(run_dir: Path) -> Path:
    """Store a run's metrics and per-example scores as the eval's baseline."""
    manifest, summary, results = load_run(run_dir)
    path = baseline_path(manifest["eval"])
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(
        path,
        {
            "eval": manifest["eval"],
            "run_id": manifest["run_id"],
            "prompt_versions_used": manifest["prompt_versions_used"],
            "git_commit": manifest["git_commit"],
            "dataset_sha256": manifest["dataset_sha256"],
            "saved_at": datetime.now(UTC).isoformat(),
            "metrics": {k: v["value"] for k, v in summary["metrics"].items()},
            "scores": {r["id"]: r["scores"] for r in results},
        },
    )
    return path


def load_baseline(eval_name: str, path: Path | None = None) -> dict[str, Any] | None:
    """Load the baseline (None if none has been saved)."""
    path = path or baseline_path(eval_name)
    if not path.exists():
        return None
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def _check(metric: str, rule: GateRule, value: float | None, base: float | None) -> list[Check]:
    fail: Status = "fail" if rule.severity == "fail" else "warn"
    checks: list[Check] = []
    if value is None:
        return [Check(metric, "present", fail, None, None, base, "metric missing from run")]
    if rule.min is not None:
        ok = value >= rule.min
        checks.append(
            Check(
                metric,
                "min",
                "pass" if ok else fail,
                value,
                rule.min,
                base,
                f"{value:.4f} {'>=' if ok else '<'} min {rule.min}",
            )
        )
    if rule.max is not None:
        ok = value <= rule.max
        checks.append(
            Check(
                metric,
                "max",
                "pass" if ok else fail,
                value,
                rule.max,
                base,
                f"{value:.4f} {'<=' if ok else '>'} max {rule.max}",
            )
        )
    if base is not None:
        if rule.max_drop is not None:
            drop = base - value
            ok = drop <= rule.max_drop + 1e-12
            checks.append(
                Check(
                    metric,
                    "max_drop",
                    "pass" if ok else fail,
                    value,
                    rule.max_drop,
                    base,
                    f"drop {drop:+.4f} vs baseline {base:.4f} (allowed {rule.max_drop})",
                )
            )
        if rule.max_increase is not None:
            rise = value - base
            ok = rise <= rule.max_increase + 1e-12
            checks.append(
                Check(
                    metric,
                    "max_increase",
                    "pass" if ok else fail,
                    value,
                    rule.max_increase,
                    base,
                    f"rise {rise:+.4f} vs baseline {base:.4f} (allowed {rule.max_increase})",
                )
            )
        if rule.max_increase_pct is not None and base > 0:
            pct = 100 * (value - base) / base
            ok = pct <= rule.max_increase_pct
            checks.append(
                Check(
                    metric,
                    "max_increase_pct",
                    "pass" if ok else fail,
                    value,
                    rule.max_increase_pct,
                    base,
                    f"{pct:+.1f}% vs baseline {base:.4f} (allowed +{rule.max_increase_pct}%)",
                )
            )
    elif (
        rule.max_drop is not None
        or rule.max_increase is not None
        or rule.max_increase_pct is not None
    ):
        checks.append(
            Check(
                metric,
                "baseline",
                "warn",
                value,
                None,
                None,
                "no baseline saved; relative rules skipped",
            )
        )
    return checks


def run_gate(
    run_dir: Path, definition: EvalDefinition, baseline_file: Path | None = None
) -> GateResult:
    """Apply the definition's gate rules to a run."""
    manifest, summary, results = load_run(run_dir)
    baseline = load_baseline(definition.name, baseline_file)
    result = GateResult(
        definition.name, manifest["run_id"], baseline["run_id"] if baseline else None
    )
    if not summary["n"]:
        result.checks.append(
            Check("examples", "present", "fail", 0, None, None, "run has no examples")
        )
    for metric, rule in definition.gate.items():
        m = summary["metrics"].get(metric)
        value = m["value"] if m else None
        base = baseline["metrics"].get(metric) if baseline else None
        checks = _check(metric, rule, value, base)
        if baseline and m and m.get("kind") == "mean":
            current = per_example(results, metric)
            old = {
                k: float(v[metric])
                for k, v in baseline["scores"].items()
                if v.get(metric) is not None
            }
            ids = sorted(set(current) & set(old))
            if ids:
                _, low, high, _ = paired_bootstrap_diff(
                    [old[i] for i in ids], [current[i] for i in ids]
                )
                for c in checks:
                    c.diff_ci95 = (low, high)
        result.checks.extend(checks)
    return result
