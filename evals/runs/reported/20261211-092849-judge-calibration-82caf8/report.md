# Eval run `20261211-092849-judge-calibration-82caf8`

Agreement of the LLM judge with 30 answers labelled 1-5 by the project author using the rubric in evals/judges/answer_quality.md (not independent annotators).

| | |
|---|---|
| Eval | `judge-calibration` (judge_pointwise) |
| Prompt | n/a |
| Models | n/a |
| Providers | fake (deterministic simulator) |
| Dataset | `datasets/judge_calibration/pointwise.jsonl` (30 examples, sha256 `7a14f0a6324e`) |
| Gateway | in-process |
| Commit | `9633c096ea6e` |
| Started | 2026-12-11T09:28:49.181644+00:00 (2.84 s) |

## Metrics

| Metric | Value | 95% CI | n |
|---|---|---|---|
| abs_error | 0.833 | [0.567, 1.100] | 30 |
| exact_agreement | 36.7% | [20.0%, 53.3%] | 30 |
| parse_rate | 100.0% | [100.0%, 100.0%] | 30 |
| within_one_agreement | 83.3% | [70.0%, 93.3%] | 30 |
| quadratic_kappa | 0.669 |  | 30 |
| spearman | 0.742 |  | 30 |
| latency_p50_ms | 276 ms |  | 30 |
| latency_p95_ms | 305 ms |  | 30 |
| error_rate | 0.0% |  | 30 |
| cost_total_usd | $0.000000 |  | 30 |
| cost_per_item_usd | $0.000000 |  | 30 |
| tokens_total | 0 |  | 30 |
| judge_cost_total_usd | $0.026606 |  | 30 |

> Offline run: answers come from the deterministic fake-provider simulator, not a
> real model. These numbers show the eval pipeline working; they say nothing
> about real model quality.
