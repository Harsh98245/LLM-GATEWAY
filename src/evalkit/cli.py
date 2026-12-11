"""``llm-eval`` command line: run, compare, gate, baseline, report, list, promote."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import typer

from evalkit.compare import compare_runs
from evalkit.definitions import list_definitions, load_definition
from evalkit.gate import run_gate, save_baseline
from evalkit.report import render_comparison, render_gate, render_run_report
from evalkit.runner import apply_overrides, resolve_run, run_eval

app = typer.Typer(
    help="Evaluate prompts and models through the LLM gateway.",
    no_args_is_help=True,
    add_completion=False,
)


def _echo(text: str) -> None:
    sys.stdout.write(text if text.endswith("\n") else text + "\n")


@app.command("list")
def list_cmd() -> None:
    """List eval definitions."""
    for d in list_definitions():
        _echo(f"{d.name:<28} {d.task:<16} {d.dataset}  (prompt: {d.target.prompt or '-'})")


@app.command()
def run(
    eval_name: str = typer.Argument(..., help="Definition name or YAML path"),
    base_url: str | None = typer.Option(None, help="Gateway URL; omit for an in-process gateway"),
    prompt: str | None = typer.Option(None, help="Override the prompt, e.g. support-triage@1.2.0"),
    limit: int | None = typer.Option(None, help="Only the first N examples"),
    record: bool = typer.Option(False, help="Save under evals/runs/reported/ (committed)"),
    label: str | None = typer.Option(None, help="Free-text label stored in the manifest"),
    gate: bool = typer.Option(False, help="Run the gate afterwards and exit 1 if it fails"),
    model: str | None = typer.Option(None, help="Override the model alias, e.g. claude"),
    judge_model: str | None = typer.Option(None, help="Override the judge alias"),
    team: str | None = typer.Option(None, help="Override the calling team"),
    live: bool = typer.Option(
        False, help="Allow real providers; needs GATEWAY_ENABLE_LIVE_PROVIDERS=true. Costs money."
    ),
) -> None:
    """Run an eval and write evals/runs/<run_id>/."""
    definition = apply_overrides(
        load_definition(eval_name), model=model, judge_model=judge_model, team=team
    )
    out = asyncio.run(
        run_eval(
            definition,
            base_url=base_url,
            limit=limit,
            prompt_override=prompt,
            record=record,
            label=label,
            live=live,
        )
    )
    _echo(render_run_report(out))
    _echo(f"run saved to {out}")
    if gate:
        result = run_gate(out, definition)
        _echo(render_gate(result))
        raise typer.Exit(0 if result.passed else 1)


@app.command()
def compare(
    run_a: str = typer.Argument(..., help="Baseline run (path, id or latest:<eval>)"),
    run_b: str = typer.Argument(..., help="Candidate run"),
    metric: str | None = typer.Option(None, help="Metric used to list changed examples"),
    output: Path | None = typer.Option(None, help="Also write the markdown here"),
) -> None:
    """Compare two runs (B - A) with paired bootstrap confidence intervals."""
    text = render_comparison(compare_runs(resolve_run(run_a), resolve_run(run_b), metric))
    _echo(text)
    if output:
        output.write_text(text, encoding="utf-8", newline="\n")


@app.command("gate")
def gate_cmd(
    run_ref: str = typer.Argument(..., help="Run to check (path, id or latest:<eval>)"),
    baseline: Path | None = typer.Option(
        None, help="Baseline file (default evals/baselines/<eval>.json)"
    ),
    output: Path | None = typer.Option(None, help="Also write the markdown here"),
) -> None:
    """Check a run against the definition's gate; exit code 1 if it fails."""
    run_dir = resolve_run(run_ref)
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    result = run_gate(run_dir, load_definition(manifest["eval"]), baseline)
    text = render_gate(result)
    _echo(text)
    if output:
        output.write_text(text, encoding="utf-8", newline="\n")
    raise typer.Exit(0 if result.passed else 1)


@app.command()
def baseline(
    run_ref: str = typer.Argument(..., help="Run to store as the eval's baseline"),
) -> None:
    """Save a run as the baseline used by `gate`."""
    path = save_baseline(resolve_run(run_ref))
    _echo(f"baseline written to {path}")


@app.command()
def report(run_ref: str = typer.Argument(..., help="Run (path, id or latest:<eval>)")) -> None:
    """Print the markdown report of a run."""
    _echo(render_run_report(resolve_run(run_ref)))


@app.command()
def promote(
    source: Path = typer.Option(
        Path("datasets/candidates/candidates.jsonl"), help="Candidate file"
    ),
    dest: Path = typer.Option(..., help="Golden dataset to append to"),
    ids: str | None = typer.Option(
        None, help="Comma-separated candidate ids (default: all reviewed)"
    ),
    dry_run: bool = typer.Option(False, help="Show what would be added"),
) -> None:
    """Move reviewed production candidates into a golden dataset (deduplicated, PII-checked)."""
    from evalkit.promote import promote_candidates

    result = promote_candidates(source, dest, ids.split(",") if ids else None, dry_run=dry_run)
    _echo(json.dumps(result, indent=2))


if __name__ == "__main__":
    app()
