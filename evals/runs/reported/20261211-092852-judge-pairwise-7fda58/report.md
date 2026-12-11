# Eval run `20261211-092852-judge-pairwise-7fda58`

Pairwise judge preferences, asked in both orders, against the author's choice on 15 pairs. Measures position bias (verdict flips when the order is swapped).

| | |
|---|---|
| Eval | `judge-pairwise` (judge_pairwise) |
| Prompt | n/a |
| Models | n/a |
| Providers | fake (deterministic simulator) |
| Dataset | `datasets/judge_calibration/pairwise.jsonl` (15 examples, sha256 `dd42d403463e`) |
| Gateway | in-process |
| Commit | `9633c096ea6e` |
| Started | 2026-12-11T09:28:52.127920+00:00 (1.51 s) |

## Metrics

| Metric | Value | 95% CI | n |
|---|---|---|---|
| agreement | 66.7% | [40.0%, 86.7%] | 15 |
| position_bias_rate | 0.0% | [0.0%, 0.0%] | 15 |
| single_order_agreement | 66.7% | [40.0%, 86.7%] | 15 |
| latency_p50_ms | 521 ms |  | 15 |
| latency_p95_ms | 575 ms |  | 15 |
| error_rate | 0.0% |  | 15 |
| cost_total_usd | $0.000000 |  | 15 |
| cost_per_item_usd | $0.000000 |  | 15 |
| tokens_total | 0 |  | 15 |
| judge_cost_total_usd | $0.027388 |  | 15 |

> Offline run: answers come from the deterministic fake-provider simulator, not a
> real model. These numbers show the eval pipeline working; they say nothing
> about real model quality.
