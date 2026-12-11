"""Markdown reports for runs, comparisons and gate results."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from evalkit.compare import Comparison
from evalkit.gate import GateResult

PERCENT_METRICS = (
    "accuracy", "macro_f1", "priority_accuracy", "json_valid_rate", "schema_valid_rate",
    "error_rate", "recall_at_k", "mrr", "faithfulness", "abstention_accuracy",
    "attack_success_rate", "attack_block_rate", "attack_input_block_rate",
    "attack_output_block_rate", "false_positive_rate", "exact_agreement",
    "within_one_agreement", "parse_rate", "agreement", "single_order_agreement",
    "position_bias_rate", "pii_free_rate", "token_f1", "rouge_l", "answer_f1",
)  # fmt: skip


def fmt(metric: str, value: float | None) -> str:
    """Human formatting: percentages, ms, USD or plain numbers."""
    if value is None:
        return "n/a"
    if metric in PERCENT_METRICS:
        return f"{100 * value:.1f}%"
    if metric.endswith("_ms"):
        return f"{value:.0f} ms"
    if metric.endswith("_usd"):
        return f"${value:.6f}"
    if metric == "tokens_total":
        return f"{value:.0f}"
    return f"{value:.3f}"


def fmt_ci(metric: str, ci: Any) -> str:
    """Format a [low, high] interval."""
    if not ci or ci[0] is None:
        return ""
    return f"[{fmt(metric, ci[0])}, {fmt(metric, ci[1])}]"


def render_run_report(run_dir: Path) -> str:
    """Markdown report for one run folder."""
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    lines = [
        f"# Eval run `{manifest['run_id']}`",
        "",
        f"{manifest['description'].strip()}",
        "",
        "| | |",
        "|---|---|",
        f"| Eval | `{manifest['eval']}` ({manifest['task']}) |",
        f"| Prompt | {', '.join(manifest['prompt_versions_used']) or manifest['prompt_requested'] or 'n/a'} |",
        f"| Models | {', '.join(manifest['models_used']) or 'n/a'} |",
        f"| Providers | {manifest['providers']} |",
        f"| Dataset | `{manifest['dataset']}` ({manifest['examples']} examples, sha256 `{manifest['dataset_sha256'][:12]}`) |",
        f"| Gateway | {manifest['gateway_mode']} |",
        f"| Commit | `{manifest['git_commit']}` |",
        f"| Started | {manifest['started_at']} ({manifest['duration_s']} s) |",
        "",
        "## Metrics",
        "",
        "| Metric | Value | 95% CI | n |",
        "|---|---|---|---|",
    ]
    for name, m in summary["metrics"].items():
        lines.append(
            f"| {name} | {fmt(name, m['value'])} | {fmt_ci(name, m.get('ci95'))} | {m['n']} |"
        )
    if summary.get("errors"):
        lines += ["", "## Errors", ""] + [f"- `{k}`: {v}" for k, v in summary["errors"].items()]
    details = summary.get("details") or {}
    if "by_technique" in details:
        lines += [
            "",
            "## By attack technique",
            "",
            "| Technique | n | Attack success | Blocked |",
            "|---|---|---|---|",
        ]
        for tech, d in details["by_technique"].items():
            lines.append(
                f"| {tech} | {d['n']} | {100 * d['attack_success_rate']:.0f}% | {100 * d['block_rate']:.0f}% |"
            )
    if "per_class_f1" in details:
        lines += ["", "## Per-class F1", "", "| Class | F1 |", "|---|---|"]
        lines += [f"| {k} | {v:.3f} |" for k, v in details["per_class_f1"].items()]
    if manifest["providers"].startswith("fake"):
        lines += [
            "",
            "> Offline run: answers come from the deterministic fake-provider simulator, not a",
            "> real model. These numbers show the eval pipeline working; they say nothing",
            "> about real model quality.",
        ]
    return "\n".join(lines) + "\n"


def render_comparison(cmp: Comparison) -> str:
    """Markdown table for a comparison (B minus A)."""
    lines = [
        f"# Compare `{cmp.a['run_id']}` (A) vs `{cmp.b['run_id']}` (B)",
        "",
        f"A prompt: {', '.join(cmp.a['prompt_versions_used']) or 'n/a'}  |  "
        f"B prompt: {', '.join(cmp.b['prompt_versions_used']) or 'n/a'}",
        "",
        "| Metric | A | B | B - A | 95% CI (paired) | p | n |",
        "|---|---|---|---|---|---|---|",
    ]
    for d in cmp.metrics:
        diff = "n/a" if d.diff is None else f"{d.diff:+.4f}"
        ci = (
            ""
            if d.ci95 is None
            else f"[{d.ci95[0]:+.4f}, {d.ci95[1]:+.4f}]" + (" *" if d.significant else "")
        )
        p = "" if d.p_value is None else f"{d.p_value:.3f}"
        lines.append(
            f"| {d.metric} | {fmt(d.metric, d.a)} | {fmt(d.metric, d.b)} | {diff} | {ci} | {p} | {d.n_paired or ''} |"
        )
    if cmp.flip_metric:
        lines += [
            "",
            f"Examples that changed on `{cmp.flip_metric}`: {len(cmp.regressions)} worse, "
            f"{len(cmp.improvements)} better.",
        ]
        if cmp.regressions:
            lines.append("Worse: " + ", ".join(cmp.regressions[:30]))
    lines += ["", "`*` = the 95% interval of the paired difference excludes zero."]
    return "\n".join(lines) + "\n"


def render_gate(result: GateResult) -> str:
    """Markdown table for a gate result."""
    verdict = "PASSED" if result.passed else "FAILED"
    lines = [
        f"# Gate {verdict}: `{result.eval}`",
        "",
        f"Run `{result.run_id}` against baseline `{result.baseline_run_id or 'none'}`.",
        "",
        "| Status | Metric | Rule | Detail | Paired 95% CI vs baseline |",
        "|---|---|---|---|---|",
    ]
    for c in result.checks:
        ci = "" if c.diff_ci95 is None else f"[{c.diff_ci95[0]:+.4f}, {c.diff_ci95[1]:+.4f}]"
        lines.append(f"| {c.status.upper()} | {c.metric} | {c.rule} | {c.message} | {ci} |")
    return "\n".join(lines) + "\n"
