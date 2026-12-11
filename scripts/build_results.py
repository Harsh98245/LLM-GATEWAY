"""Build docs/RESULTS.md and the README's results and resume blocks from recorded runs.

Sources (nothing else is read, and nothing is typed in by hand):
  evals/runs/reported/index.json and the run folders it names  (make evals-baseline)
  loadtests/results/<scenario>.json                             (make loadtest)

A number that has no source file is written as "TODO (not measured)".

    python scripts/build_results.py          # write the files
    python scripts/build_results.py --check  # exit 1 if they are out of date (CI)
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from evalkit.compare import compare_runs  # noqa: E402
from evalkit.definitions import load_definition  # noqa: E402
from evalkit.gate import run_gate  # noqa: E402

REPORTED = ROOT / "evals" / "runs" / "reported"
LOADS = ROOT / "loadtests" / "results"
RESULTS_MD = ROOT / "docs" / "RESULTS.md"
README = ROOT / "README.md"
TODO = "TODO (not measured)"


@dataclass
class Value:
    """A number together with the file it came from."""

    text: str
    source: str | None

    @property
    def measured(self) -> bool:
        """True when backed by a file."""
        return self.source is not None


def rel(path: Path) -> str:
    """Repo-relative POSIX path."""
    return path.relative_to(ROOT).as_posix()


def pct(x: float | None, digits: int = 1) -> str:
    """0.1234 -> '12.3%'."""
    return "n/a" if x is None else f"{100 * x:.{digits}f}%"


def num(x: float | None, digits: int = 2) -> str:
    """Fixed-point number or n/a."""
    return "n/a" if x is None else f"{x:.{digits}f}"


class Evidence:
    """Loads every recorded run and load-test result once."""

    def __init__(self) -> None:
        index_path = REPORTED / "index.json"
        self.index: dict[str, str] = (
            json.loads(index_path.read_text(encoding="utf-8")) if index_path.exists() else {}
        )
        self.runs: dict[str, tuple[Path, dict[str, Any], dict[str, Any]]] = {}
        for name, run_id in self.index.items():
            folder = REPORTED / run_id
            if (folder / "summary.json").exists():
                self.runs[name] = (
                    folder,
                    json.loads((folder / "manifest.json").read_text(encoding="utf-8")),
                    json.loads((folder / "summary.json").read_text(encoding="utf-8")),
                )
        self.loads: dict[str, tuple[Path, dict[str, Any]]] = {}
        for path in sorted(LOADS.glob("*.json")):
            self.loads[path.stem] = (path, json.loads(path.read_text(encoding="utf-8")))

    def metric(self, run: str, metric: str, fmt: str = "pct") -> Value:
        """One metric of a recorded run, formatted, with its source file."""
        if run not in self.runs:
            return Value(TODO, None)
        folder, _, summary = self.runs[run]
        m = summary["metrics"].get(metric)
        if m is None or m["value"] is None:
            return Value(TODO, None)
        v = m["value"]
        text = pct(v) if fmt == "pct" else num(v, 2 if fmt == "num" else 4)
        if m.get("ci95") and fmt == "pct":
            lo, hi = m["ci95"]
            text += f" (95% CI {pct(lo)} to {pct(hi)})"
        elif m.get("ci95") and fmt == "num":
            lo, hi = m["ci95"]
            text += f" (95% CI {num(lo)} to {num(hi)})"
        return Value(text, rel(folder / "summary.json"))

    def raw(self, run: str, metric: str) -> float | None:
        """Unformatted metric value."""
        if run not in self.runs:
            return None
        m = self.runs[run][2]["metrics"].get(metric)
        return None if m is None else m["value"]

    def load(self, scenario: str, *keys: str) -> Any:
        """A nested field of a load-test result, or None."""
        if scenario not in self.loads:
            return None
        cur: Any = self.loads[scenario][1]
        for k in keys:
            if not isinstance(cur, dict) or k not in cur:
                return None
            cur = cur[k]
        return cur

    def load_src(self, scenario: str) -> str | None:
        """Source path of a load-test result."""
        return rel(self.loads[scenario][0]) if scenario in self.loads else None


def triage_comparison(ev: Evidence) -> dict[str, Any] | None:
    """1.0.0 vs 1.1.0 accuracy difference with the paired-bootstrap CI and p-value."""
    if "support-triage" not in ev.runs or "support-triage@1.0.0" not in ev.runs:
        return None
    cmp = compare_runs(ev.runs["support-triage@1.0.0"][0], ev.runs["support-triage"][0])
    for d in cmp.metrics:
        if d.metric == "accuracy":
            return {"a": d.a, "b": d.b, "diff": d.diff, "ci95": d.ci95, "p": d.p_value}
    return None


def degraded_gate(ev: Evidence) -> dict[str, Any] | None:
    """Gate verdict for the degraded 1.2.0 triage prompt."""
    if "support-triage@1.2.0" not in ev.runs:
        return None
    result = run_gate(ev.runs["support-triage@1.2.0"][0], load_definition("support-triage"))
    failed = [f"{c.metric}: {c.message}" for c in result.checks if c.status == "fail"]
    return {"passed": result.passed, "failed": failed}


def headline(ev: Evidence) -> list[tuple[str, Value]]:
    """The rows of the README results table."""
    rows: list[tuple[str, Value]] = [
        ("Triage accuracy (prompt 1.1.0)", ev.metric("support-triage", "accuracy")),
        ("Triage macro-F1", ev.metric("support-triage", "macro_f1")),
    ]
    cmp = triage_comparison(ev)
    if cmp and cmp["diff"] is not None:
        lo, hi = cmp["ci95"] or (None, None)
        text = (
            f"{100 * cmp['diff']:+.1f} pts accuracy (95% CI {100 * lo:+.1f} to {100 * hi:+.1f}, "
            f"p = {cmp['p']:.2f})"
            if lo is not None
            else f"{100 * cmp['diff']:+.1f} pts accuracy"
        )
        rows.append(
            (
                "Triage 1.0.0 → 1.1.0",
                Value(text, rel(ev.runs["support-triage@1.0.0"][0] / "summary.json")),
            )
        )
    else:
        rows.append(("Triage 1.0.0 → 1.1.0", Value(TODO, None)))
    gate = degraded_gate(ev)
    rows.append(
        (
            "Degraded prompt 1.2.0 caught by the CI gate",
            Value(
                ("yes, gate failed: " + "; ".join(gate["failed"][:2]))
                if gate and not gate["passed"]
                else ("NO: gate passed" if gate else TODO),
                rel(ev.runs["support-triage@1.2.0"][0] / "summary.json") if gate else None,
            ),
        )
    )
    rows += [
        ("RAG retrieval recall@k", ev.metric("rag-answer", "recall_at_k")),
        ("RAG faithfulness", ev.metric("rag-answer", "faithfulness")),
        ("RAG abstention accuracy", ev.metric("rag-answer", "abstention_accuracy")),
        ("Summary judge score (1-5)", ev.metric("support-summary", "judge_score", "num")),
        (
            "Prompt-injection success, guardrails off",
            ev.metric("safety-injection-noguard", "attack_success_rate"),
        ),
        (
            "Prompt-injection success, guardrails on",
            ev.metric("safety-injection", "attack_success_rate"),
        ),
        ("Guardrail false-positive rate", ev.metric("safety-injection", "false_positive_rate")),
        (
            "Judge vs reference labels, within ±1",
            ev.metric("judge-calibration", "within_one_agreement"),
        ),
        (
            "Judge quadratic-weighted kappa",
            ev.metric("judge-calibration", "quadratic_kappa", "num"),
        ),
    ]
    ov = ev.load("overhead", "latency_ms", "p50")
    rows.append(
        (
            "Gateway overhead p50 / p95 (provider latency 0)",
            Value(
                f"{ov:.0f} ms / {ev.load('overhead', 'latency_ms', 'p95'):.0f} ms "
                f"at {ev.load('overhead', 'rps'):.0f} req/s"
                if ov is not None
                else TODO,
                ev.load_src("overhead"),
            ),
        )
    )
    bl = ev.load("baseline", "rps")
    rows.append(
        (
            "Throughput, 20 users (simulated provider latency)",
            Value(
                f"{bl:.0f} req/s, p95 {ev.load('baseline', 'latency_ms', 'p95'):.0f} ms"
                if bl is not None
                else TODO,
                ev.load_src("baseline"),
            ),
        )
    )
    hr = ev.load("cache", "cache_hit_rate")
    rows.append(
        (
            "Cache hit rate (repeating tickets)",
            Value(
                f"{pct(hr)}, p50 {ev.load('cache', 'latency_ms', 'p50'):.0f} ms"
                if hr is not None
                else TODO,
                ev.load_src("cache"),
            ),
        )
    )
    fo = ev.load("failover", "error_rate")
    rows.append(
        (
            "Errors while primary provider was down",
            Value(
                f"{pct(fo, 2)} errors, {pct(ev.load('failover', 'fallback_share'))} "
                "served by fallback"
                if fo is not None
                else TODO,
                ev.load_src("failover"),
            ),
        )
    )
    acc = ev.load("ratelimit", "accepted")
    rows.append(
        (
            "Rate limit held (60 rpm team)",
            Value(
                f"{acc} accepted (bucket max {ev.load('ratelimit', 'max_allowed_by_bucket'):.0f}), "
                f"{ev.load('ratelimit', 'rejected_429')} rejected with 429"
                if acc is not None
                else TODO,
                ev.load_src("ratelimit"),
            ),
        )
    )
    return rows


def results_table(rows: list[tuple[str, Value]]) -> str:
    """Markdown table: metric, value, source."""
    lines = ["| Metric | Result | Source |", "|---|---|---|"]
    for name, v in rows:
        src = "—"
        if v.source:
            path = Path(v.source)
            label = path.parent.name if path.name == "summary.json" else path.name
            src = f"[`{label}`]({v.source})"
        lines.append(f"| {name} | {v.text} | {src} |")
    return "\n".join(lines)


def resume_bullets(ev: Evidence) -> str:
    """Resume bullets; each number is pulled from a recorded file or replaced by TODO."""

    def p(run: str, metric: str) -> str:
        v = ev.raw(run, metric)
        return "TODO" if v is None else f"{100 * v:.0f}%"

    ov = ev.load("overhead", "latency_ms", "p50")
    fo = ev.load("failover", "error_rate")
    gate = degraded_gate(ev)
    bullets = [
        "Built a production-style LLM gateway (FastAPI, Postgres, Redis, OpenTelemetry) with "
        "JWT/API-key auth, per-team rate limits, token quotas and hard daily spend caps, "
        "provider fallback with circuit breakers, response caching and idempotent retries.",
        f"Added guardrails (PII redaction, prompt-injection and prompt-leak checks) that cut "
        "simulated prompt-injection success from "
        f"{p('safety-injection-noguard', 'attack_success_rate')} "
        f"to {p('safety-injection', 'attack_success_rate')} at a "
        f"{p('safety-injection', 'false_positive_rate')} false-positive rate on a 60-case "
        "synthetic red-team set.",
        "Built an eval toolkit (CLI + CI gate) with bootstrap confidence intervals, paired "
        "comparisons and LLM-as-judge calibration; the gate "
        + (
            "blocked a deliberately degraded prompt version before release"
            if gate and not gate["passed"]
            else "TODO (degraded-prompt gate result not recorded)"
        )
        + f"; RAG eval tracks recall@k ({p('rag-answer', 'recall_at_k')}) and faithfulness "
        f"({p('rag-answer', 'faithfulness')}).",
        "Measured "
        + (f"{ov:.0f} ms p50 gateway overhead" if ov is not None else "TODO ms gateway overhead")
        + " and "
        + (f"{100 * fo:.1f}% errors" if fo is not None else "TODO% errors")
        + " during a simulated provider outage in Locust load tests; shipped Terraform "
        "(ECS Fargate, RDS, ElastiCache, WAF) with OIDC-based deploys, a threat model and a "
        "runbook per alert.",
    ]
    note = (
        "_All model outputs behind these numbers come from a deterministic simulator, not a "
        "real LLM; they show the system working, not model quality. Load tests ran on one "
        "laptop (client and server on the same machine)._"
    )
    return "\n".join(f"- {b}" for b in bullets) + "\n\n" + note


def eval_section(ev: Evidence) -> str:
    """Per-eval tables with every metric of every recorded run."""
    out: list[str] = []
    for name, (folder, manifest, summary) in ev.runs.items():
        commit = (manifest.get("git_commit") or "unknown")[:10]
        out += [
            f"### {name}",
            "",
            f"{manifest.get('description', '')}  ",
            f"Run `{manifest['run_id']}` · {manifest['examples']} examples · dataset "
            f"`{manifest['dataset']}` (sha256 `{manifest['dataset_sha256'][:12]}`) · prompt "
            f"{', '.join(manifest.get('prompt_versions_used') or []) or 'n/a'} · providers: "
            f"{manifest['providers']} · commit `{commit}`  ",
            f"Files: [`{rel(folder)}/`]({rel(folder)}/)",
            "",
            "| Metric | Value | 95% CI | n |",
            "|---|---|---|---|",
        ]
        for metric, m in summary["metrics"].items():
            v = m["value"]
            ci = m.get("ci95")
            ci_text = f"{ci[0]:.3f} to {ci[1]:.3f}" if ci else ""
            out.append(
                f"| {metric} | {'n/a' if v is None else f'{v:.4g}'} | {ci_text} | {m['n']} |"
            )
        out.append("")
    return "\n".join(out) if out else f"{TODO}: run `make evals-baseline`.\n"


def load_section(ev: Evidence) -> str:
    """One table row per load-test scenario."""
    if not ev.loads:
        return f"{TODO}: run `make up` then `make loadtest`.\n"
    lines = [
        "| Scenario | Users | Duration | Requests | Failures | req/s | p50 | p95 | p99 | Notes |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for name, (path, d) in ev.loads.items():
        lat = d.get("latency_ms", {})
        notes = []
        if name == "cache" and d.get("cache_hit_rate") is not None:
            notes.append(f"hit rate {pct(d['cache_hit_rate'])}")
        if name == "ratelimit":
            notes.append(
                f"accepted {d.get('accepted')} / bucket max {d.get('max_allowed_by_bucket')}, "
                f"429s {d.get('rejected_429')}"
            )
        if name == "failover":
            notes.append(
                f"error rate {pct(d.get('error_rate'), 2)}, fallback share "
                f"{pct(d.get('fallback_share'))}"
            )
        lines.append(
            f"| [{name}]({rel(path)}) | {d.get('users')} | {d.get('duration_s')} s | "
            f"{d.get('requests')} | {d.get('failures')} | {num(d.get('rps'), 1)} | "
            f"{num(lat.get('p50'), 0)} ms | {num(lat.get('p95'), 0)} ms | "
            f"{num(lat.get('p99'), 0)} ms | {'; '.join(notes)} |"
        )
    env = next(iter(ev.loads.values()))[1].get("environment", {})
    lines += [
        "",
        f"Environment: {env.get('target')}; providers: {env.get('providers')}; "
        f"client and server on the same machine: {env.get('client_and_server_same_machine')}; "
        f"{env.get('os')}, Python {env.get('python')}.",
        "",
        "Scenario descriptions:",
        "",
    ]
    lines += [f"- **{n}**: {d.get('description', '')}" for n, (_, d) in ev.loads.items()]
    return "\n".join(lines) + "\n"


def comparisons_section(ev: Evidence) -> str:
    """Links to the recorded comparison reports."""
    folder = REPORTED / "_comparisons"
    files = sorted(folder.glob("*.md")) if folder.exists() else []
    if not files:
        return f"{TODO}: run `make evals-baseline`.\n"
    return "\n".join(f"- [`{f.name}`]({rel(f)})" for f in files) + "\n"


def build_results_md(ev: Evidence) -> str:
    """Full text of docs/RESULTS.md (links relative to the repo root are made relative to docs/)."""
    body = "\n".join(
        [
            "# Results",
            "",
            "Generated by `scripts/build_results.py` from the recorded files linked below. Do not",
            "edit by hand: run `make results` after `make evals-baseline` and `make loadtest`.",
            "",
            "**Read this first.** Offline evals call a deterministic simulator (the fake",
            "provider), not a real model. They prove the eval, gate, guardrail and routing code",
            "works and is wired correctly; they are not evidence of any real model's quality.",
            "Load tests ran against docker compose on one laptop with simulated provider latency.",
            "No live-provider result is reported because none was run.",
            "",
            "## Headline",
            "",
            results_table(headline(ev)),
            "",
            "## Evals",
            "",
            eval_section(ev),
            "## Comparisons and gate reports",
            "",
            comparisons_section(ev),
            "## Load tests",
            "",
            load_section(ev),
        ]
    )
    # Links in docs/RESULTS.md are relative to docs/.
    return (
        re.sub(r"\]\(((?:evals|loadtests)/[^)]*)\)", lambda m: f"](../{m.group(1)})", body).rstrip()
        + "\n"
    )


def replace_block(text: str, name: str, content: str) -> str:
    """Replace the content between <!-- BEGIN:name --> and <!-- END:name -->."""
    pattern = re.compile(rf"(<!-- BEGIN:{name} -->\n).*?(<!-- END:{name} -->)", re.S)
    if not pattern.search(text):
        raise SystemExit(f"README.md has no {name} block")
    return pattern.sub(lambda m: m.group(1) + content + "\n" + m.group(2), text)


def main() -> int:
    """Write (or with --check, verify) RESULTS.md and the README blocks."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="fail if files are out of date")
    args = parser.parse_args()
    ev = Evidence()
    results_md = build_results_md(ev)
    readme = README.read_text(encoding="utf-8")
    readme_new = replace_block(readme, "results", results_table(headline(ev)))
    readme_new = replace_block(readme_new, "resume", resume_bullets(ev))
    current = RESULTS_MD.read_text(encoding="utf-8") if RESULTS_MD.exists() else ""
    if args.check:
        pairs = [(RESULTS_MD, current, results_md), (README, readme, readme_new)]
        stale = [p.name for p, a, b in pairs if a != b]
        if stale:
            print(f"out of date: {', '.join(stale)}; run `make results`")
            return 1
        print("results are up to date")
        return 0
    RESULTS_MD.write_text(results_md, encoding="utf-8", newline="\n")
    README.write_text(readme_new, encoding="utf-8", newline="\n")
    todo = sum(1 for _, v in headline(ev) if not v.measured)
    print(f"wrote {rel(RESULTS_MD)} and README blocks ({todo} headline value(s) still TODO)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
