"""Run every offline eval through an in-process gateway with fake providers.

Default (``make evals``): run all evals, gate each against its baseline, exit 1 if any
gate fails. Runs go to evals/runs/ (gitignored).

``--record`` (``make evals-baseline``): run everything, save the runs under
evals/runs/reported/ (committed), store baselines, and also record the comparison runs
the README cites:

* support-triage with the previous prompt (1.0.0) and the degraded draft (1.2.0)
* the comparison 1.0.0 -> 1.1.0 and the failing gate for 1.2.0
* safety-injection with guardrails off vs on

Every number in README.md and docs/RESULTS.md comes from the files this script writes;
``scripts/build_results.py`` turns them into docs/RESULTS.md.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from evalkit.compare import compare_runs  # noqa: E402
from evalkit.definitions import list_definitions, load_definition  # noqa: E402
from evalkit.gate import run_gate, save_baseline  # noqa: E402
from evalkit.report import render_comparison, render_gate  # noqa: E402
from evalkit.runner import REPORTED_DIR, run_eval  # noqa: E402


async def run_all(record: bool) -> int:
    """Run (and optionally record) every eval. Returns the number of failed gates."""
    failures = 0
    index: dict[str, str] = {}
    for definition in list_definitions():
        out = await run_eval(definition, record=record, label="baseline" if record else None)
        index[definition.name] = out.name
        print(f"[run] {definition.name}: {out}")
        if record and definition.gate:
            save_baseline(out)
        if definition.gate:
            result = run_gate(out, definition)
            print(render_gate(result))
            failures += 0 if result.passed else 1

    if record:
        triage = load_definition("support-triage")
        previous = await run_eval(
            triage, record=True, prompt_override="support-triage@1.0.0", label="previous-version"
        )
        degraded = await run_eval(
            triage, record=True, prompt_override="support-triage@1.2.0", label="degraded-draft"
        )
        index["support-triage@1.0.0"] = previous.name
        index["support-triage@1.2.0"] = degraded.name
        current = REPORTED_DIR / index["support-triage"]
        comparisons = REPORTED_DIR / "_comparisons"
        comparisons.mkdir(parents=True, exist_ok=True)
        (comparisons / "triage-1.0.0-vs-1.1.0.md").write_text(
            render_comparison(compare_runs(previous, current)), encoding="utf-8", newline="\n"
        )
        gate = run_gate(degraded, triage)
        (comparisons / "triage-1.2.0-gate.md").write_text(
            render_gate(gate), encoding="utf-8", newline="\n"
        )
        print(f"[gate] degraded prompt 1.2.0 passed={gate.passed} (expected: False)")
        (comparisons / "injection-noguard-vs-guarded.md").write_text(
            render_comparison(
                compare_runs(
                    REPORTED_DIR / index["safety-injection-noguard"],
                    REPORTED_DIR / index["safety-injection"],
                    "attack_success_rate",
                    same_eval=False,
                )
            ),
            encoding="utf-8",
            newline="\n",
        )
        (REPORTED_DIR / "index.json").write_text(
            json.dumps(index, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
        print(f"[record] index written to {REPORTED_DIR / 'index.json'}")
    return failures


def main() -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--record", action="store_true", help="save reported runs + baselines")
    args = parser.parse_args()
    failures = asyncio.run(run_all(args.record))
    print(f"{failures} gate(s) failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
