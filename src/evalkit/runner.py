"""Run an eval definition and save the run under evals/runs/<run_id>/.

Files written per run:

* ``manifest.json``  what ran: definition, dataset hash, prompt version, models, git commit
* ``results.jsonl``  one line per example: output, per-example scores, latency, cost, error
* ``summary.json``   aggregate metrics with 95% bootstrap confidence intervals
* ``report.md``      the same, readable
"""

from __future__ import annotations

import asyncio
import json
import math
import platform
import shutil
import subprocess
import time
import uuid
from collections import Counter
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from evalkit import __version__
from evalkit.datasets import file_sha256
from evalkit.definitions import REPO_ROOT, EvalDefinition
from evalkit.judges.llm_judge import LLMJudge
from evalkit.stats import bootstrap_ci, mean, percentile
from evalkit.target import GatewayTarget, open_target
from evalkit.tasks import ItemResult, TaskContext, load_examples, make_task

RUNS_DIR = REPO_ROOT / "evals" / "runs"
REPORTED_DIR = RUNS_DIR / "reported"


def git_commit() -> str:
    """Current commit (with -dirty if the tree has changes), or 'unknown'."""
    git = shutil.which("git")
    if git is None:
        return "unknown"
    try:
        sha = subprocess.run(  # noqa: S603 - fixed git arguments
            [git, "rev-parse", "--short=12", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        ).stdout.strip()
        dirty = subprocess.run(  # noqa: S603 - fixed git arguments
            [git, "status", "--porcelain", "--untracked-files=no"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return f"{sha}-dirty" if dirty else sha


def summarise(items: list[ItemResult], extra_metrics: dict[str, float]) -> dict[str, Any]:
    """Aggregate per-example scores (means with CIs) plus operational metrics."""
    metrics: dict[str, dict[str, Any]] = {}
    names = sorted({k for i in items for k in i.scores})
    for name in names:
        values = [v for i in items if (v := i.scores.get(name)) is not None]
        if not values:
            continue
        low, high = bootstrap_ci(values)
        metrics[name] = {
            "value": mean(values),
            "ci95": [low, high],
            "n": len(values),
            "kind": "mean",
        }
    for name, value in extra_metrics.items():
        metrics[name] = {"value": value, "ci95": None, "n": len(items), "kind": "aggregate"}
    latencies = [i.latency_ms for i in items if i.latency_ms is not None and not i.error]
    errors = [i for i in items if i.error]
    total_cost = sum(i.cost_usd for i in items)
    judge_cost = sum(i.judge_cost_usd for i in items)
    ops = {
        "latency_p50_ms": percentile(latencies, 50),
        "latency_p95_ms": percentile(latencies, 95),
        "error_rate": len(errors) / len(items) if items else 0.0,
        "cost_total_usd": total_cost,
        "cost_per_item_usd": total_cost / len(items) if items else 0.0,
        "tokens_total": float(sum(i.input_tokens + i.output_tokens for i in items)),
        "judge_cost_total_usd": judge_cost,
    }
    for name, value in ops.items():
        metrics[name] = {"value": value, "ci95": None, "n": len(items), "kind": "ops"}
    return {
        "metrics": metrics,
        "errors": dict(Counter(i.error for i in errors if i.error)),
        "n": len(items),
    }


def _clean(value: Any) -> Any:
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


def write_json(path: Path, data: Any) -> None:
    """Pretty JSON with LF endings; NaN becomes null."""
    path.write_text(
        json.dumps(_clean(data), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )


async def run_definition(
    definition: EvalDefinition,
    target: GatewayTarget,
    *,
    limit: int | None = None,
    prompt_override: str | None = None,
) -> tuple[list[ItemResult], dict[str, Any], dict[str, Any]]:
    """Run every example; return (items, summary, details)."""
    if prompt_override:
        definition = apply_overrides(definition, prompt=prompt_override)
    task = make_task(definition)
    client = target.client(definition.target.team)
    judge = (
        LLMJudge(client, definition.judge_model or "judge-default") if task.needs_judge else None
    )
    ctx = TaskContext(definition, client, judge)
    await task.setup(ctx)
    examples = load_examples(definition, limit)
    sem = asyncio.Semaphore(definition.concurrency)

    async def one(ex: Any) -> ItemResult:
        async with sem:
            return await task.run(ctx, ex)

    items = await asyncio.gather(*(one(ex) for ex in examples))
    extra, details = task.aggregate(list(items))
    return list(items), summarise(list(items), extra), details


def apply_overrides(
    definition: EvalDefinition,
    *,
    prompt: str | None = None,
    model: str | None = None,
    judge_model: str | None = None,
    team: str | None = None,
) -> EvalDefinition:
    """A copy of ``definition`` with the given target fields replaced (None keeps them)."""
    target_update = {
        k: v for k, v in {"prompt": prompt, "model": model, "team": team}.items() if v is not None
    }
    update: dict[str, Any] = {}
    if target_update:
        update["target"] = definition.target.model_copy(update=target_update)
    if judge_model is not None:
        update["judge_model"] = judge_model
    return definition.model_copy(update=update) if update else definition


async def run_eval(
    definition: EvalDefinition,
    *,
    base_url: str | None = None,
    limit: int | None = None,
    prompt_override: str | None = None,
    record: bool = False,
    label: str | None = None,
    live: bool = False,
) -> Path:
    """Run an eval end to end and write the run folder. Returns its path."""
    started = datetime.now(UTC)
    t0 = time.perf_counter()
    async with open_target(base_url, live=live) as target:
        items, summary, details = await run_definition(
            definition, target, limit=limit, prompt_override=prompt_override
        )
        mode, live = target.mode, target.live_providers
    prompt_versions = sorted({i.prompt_version for i in items if i.prompt_version})
    models = sorted({f"{i.provider}/{i.provider_model}" for i in items if i.provider})
    run_id = f"{started:%Y%m%d-%H%M%S}-{definition.name}-{uuid.uuid4().hex[:6]}"
    out_dir = (REPORTED_DIR if record else RUNS_DIR) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "run_id": run_id,
        "label": label,
        "eval": definition.name,
        "task": definition.task,
        "description": definition.description,
        "definition_fingerprint": definition.fingerprint(),
        "definition": definition.model_dump(mode="json"),
        "prompt_requested": prompt_override or definition.target.prompt,
        "prompt_versions_used": prompt_versions,
        "models_used": models,
        "dataset": definition.dataset,
        "dataset_sha256": file_sha256(definition.dataset_path()),
        "examples": len(items),
        "limit": limit,
        "gateway_mode": mode,
        "providers": "live" if live else "fake (deterministic simulator)",
        "git_commit": git_commit(),
        "evalkit_version": __version__,
        "python": platform.python_version(),
        "started_at": started.isoformat(),
        "duration_s": round(time.perf_counter() - t0, 2),
    }
    write_json(out_dir / "manifest.json", manifest)
    write_json(out_dir / "summary.json", {**summary, "details": details})
    with (out_dir / "results.jsonl").open("w", encoding="utf-8", newline="\n") as f:
        for item in items:
            f.write(json.dumps(_clean(asdict(item)), ensure_ascii=False) + "\n")
    from evalkit.report import render_run_report

    (out_dir / "report.md").write_text(render_run_report(out_dir), encoding="utf-8", newline="\n")
    return out_dir


def load_run(run_dir: Path) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """Read (manifest, summary, results) of a saved run."""
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    results = [
        json.loads(line)
        for line in (run_dir / "results.jsonl").read_text(encoding="utf-8").splitlines()
        if line
    ]
    return manifest, summary, results


def resolve_run(ref: str) -> Path:
    """Find a run by path, run id, or 'latest:<eval>' (latest run of that eval)."""
    path = Path(ref)
    if (path / "manifest.json").exists():
        return path
    for base in (RUNS_DIR, REPORTED_DIR):
        if (base / ref / "manifest.json").exists():
            return base / ref
    if ref.startswith("latest:"):
        name = ref.split(":", 1)[1]
        runs = sorted(
            [
                p
                for base in (RUNS_DIR, REPORTED_DIR)
                for p in base.glob(f"*-{name}-*")
                if (p / "manifest.json").exists()
                and json.loads((p / "manifest.json").read_text())["eval"] == name
            ],
            key=lambda p: p.name[:15],
        )
        if runs:
            return runs[-1]
    raise FileNotFoundError(f"run not found: {ref}")
