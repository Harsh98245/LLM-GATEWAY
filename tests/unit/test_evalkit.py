"""evalkit unit tests: metrics, stats, gate rules, and a small in-process run."""

import json
from pathlib import Path

import pytest

from evalkit.datasets import DatasetError, load_dataset
from evalkit.definitions import EvalDefinition, GateRule, list_definitions, load_definition
from evalkit.gate import _check
from evalkit.metrics import (
    accuracy,
    cohen_kappa,
    confusion_matrix,
    faithfulness,
    macro_f1,
    mrr,
    recall_at_k,
    rouge_l,
    spearman,
    token_f1,
)
from evalkit.stats import bootstrap_ci, paired_bootstrap_diff, percentile


def test_classification_metrics() -> None:
    gold = ["a", "a", "b", "b"]
    pred = ["a", "b", "b", None]
    assert accuracy(gold, pred) == 0.5
    assert macro_f1(gold, pred) == pytest.approx((2 / 3 + 1 / 2) / 2)
    assert confusion_matrix(gold, pred) == {"a": {"a": 1, "b": 1}, "b": {"<none>": 1, "b": 1}}


def test_text_metrics() -> None:
    assert token_f1("the card is blocked", "card blocked") == 1.0
    assert token_f1("", "x") == 0.0
    assert 0 < rouge_l("refund arrived late today", "the refund arrived late") < 1


def test_rag_metrics() -> None:
    assert recall_at_k(["d1", "d2", "d3"], ["d3"], 2) == 0.0
    assert recall_at_k(["d1", "d2", "d3"], ["d3"], 3) == 1.0
    assert mrr(["d1", "d2"], ["d2"]) == 0.5
    ctx = ["Disputes must be filed within 60 days of the statement date."]
    assert faithfulness("Disputes must be filed within 60 days.", ctx) == 1.0
    assert (
        faithfulness("Disputes must be filed within 60 days. Fees apply in every province.", ctx)
        == 0.5
    )


def test_agreement() -> None:
    assert cohen_kappa([1, 2, 3], [1, 2, 3], [1, 2, 3]) == 1.0
    assert cohen_kappa([1, 2, 3, 4, 5], [2, 3, 4, 5, 5], [1, 2, 3, 4, 5], weights="quadratic") > 0.7
    assert spearman([1, 2, 3], [10, 20, 30]) == pytest.approx(1.0)


def test_stats() -> None:
    assert percentile([1, 2, 3, 4], 50) == 2.5
    low, high = bootstrap_ci([0, 1] * 50)
    assert low < 0.5 < high
    d, _, hi, p = paired_bootstrap_diff([1] * 40, [0] * 40)
    assert d == -1 and hi == -1 and p == 0
    d, _, hi, p = paired_bootstrap_diff([1, 0] * 20, [1, 0] * 20)
    assert d == 0 and p == 1.0


def test_dataset_validation(tmp_path: Path) -> None:
    p = tmp_path / "d.jsonl"
    p.write_text('{"id": "a", "input": {}}\n{"id": "a", "input": {}}\n', encoding="utf-8")
    with pytest.raises(DatasetError, match="duplicate"):
        load_dataset(p)
    p.write_text('{"id": "a", "input": "text"}\n', encoding="utf-8")
    with pytest.raises(DatasetError, match="input"):
        load_dataset(p)


def test_all_definitions_load_and_datasets_exist() -> None:
    defs = list_definitions()
    assert {d.name for d in defs} >= {"support-triage", "rag-answer", "safety-injection"}
    for d in defs:
        assert d.dataset_path().exists(), d.name
        assert load_dataset(d.dataset_path())


def test_gate_rules() -> None:
    rule = GateRule(min=0.7, max_drop=0.03)
    assert all(c.status == "pass" for c in _check("accuracy", rule, 0.78, 0.79))
    statuses = {c.rule: c.status for c in _check("accuracy", rule, 0.74, 0.79)}
    assert statuses == {"min": "pass", "max_drop": "fail"}
    warn = _check("latency_p95_ms", GateRule(max_increase_pct=25, severity="warn"), 400, 300)
    assert warn[0].status == "warn"
    assert _check("x", GateRule(min=1), None, None)[0].status == "fail"


async def test_small_in_process_run_and_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from evalkit import gate as gate_mod
    from evalkit import runner

    monkeypatch.setattr(runner, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(gate_mod, "BASELINES_DIR", tmp_path / "baselines")
    definition = load_definition("support-triage")
    good = await runner.run_eval(definition, limit=12)
    manifest = json.loads((good / "manifest.json").read_text())
    assert manifest["prompt_versions_used"] == ["support-triage@1.1.0"]
    assert manifest["providers"].startswith("fake")
    assert (good / "report.md").read_text().startswith("# Eval run")
    gate_mod.save_baseline(good)
    # Against itself every relative check passes (12 examples may miss the absolute floor).
    same = gate_mod.run_gate(good, definition)
    assert all(c.status != "fail" for c in same.checks if c.rule != "min")
    bad = await runner.run_eval(definition, limit=12, prompt_override="support-triage@1.2.0")
    result = gate_mod.run_gate(bad, definition)
    assert not result.passed
    assert any(c.metric == "json_valid_rate" and c.status == "fail" for c in result.checks)


def test_definition_rejects_unknown_fields() -> None:
    with pytest.raises(ValueError):
        EvalDefinition.model_validate(
            {"name": "x", "description": "d", "task": "triage", "dataset": "x", "oops": 1}
        )


def test_apply_overrides_replaces_only_given_fields() -> None:
    from evalkit.runner import apply_overrides

    d = load_definition("support-summary")
    same = apply_overrides(d)
    assert same is d
    o = apply_overrides(d, model="claude", judge_model="claude-judge", team="platform-admin")
    assert (o.target.model, o.judge_model, o.target.team) == (
        "claude",
        "claude-judge",
        "platform-admin",
    )
    assert o.target.prompt == d.target.prompt
    assert d.target.model != "claude"


async def test_live_target_needs_env_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    from evalkit.target import open_target

    monkeypatch.delenv("GATEWAY_ENABLE_LIVE_PROVIDERS", raising=False)
    with pytest.raises(RuntimeError, match="GATEWAY_ENABLE_LIVE_PROVIDERS"):
        async with open_target(live=True):
            pass
