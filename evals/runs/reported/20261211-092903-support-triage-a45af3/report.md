# Eval run `20261211-092903-support-triage-a45af3`

Classify synthetic support tickets into six categories and a priority, replying in JSON. Includes deliberately ambiguous tickets that mention two categories.

| | |
|---|---|
| Eval | `support-triage` (triage) |
| Prompt | support-triage@1.1.0 |
| Models | fake-primary/fake-large |
| Providers | fake (deterministic simulator) |
| Dataset | `datasets/golden/support_triage.jsonl` (78 examples, sha256 `40bd132d0671`) |
| Gateway | in-process |
| Commit | `9633c096ea6e` |
| Started | 2026-12-11T09:29:03.379816+00:00 (2.71 s) |

## Metrics

| Metric | Value | 95% CI | n |
|---|---|---|---|
| accuracy | 76.9% | [66.7%, 85.9%] | 78 |
| json_valid_rate | 100.0% | [100.0%, 100.0%] | 78 |
| priority_accuracy | 75.6% | [65.4%, 84.6%] | 78 |
| schema_valid_rate | 100.0% | [100.0%, 100.0%] | 78 |
| macro_f1 | 75.5% |  | 78 |
| latency_p50_ms | 216 ms |  | 78 |
| latency_p95_ms | 256 ms |  | 78 |
| error_rate | 0.0% |  | 78 |
| cost_total_usd | $0.058360 |  | 78 |
| cost_per_item_usd | $0.000748 |  | 78 |
| tokens_total | 18052 |  | 78 |
| judge_cost_total_usd | $0.000000 |  | 78 |

## Per-class F1

| Class | F1 |
|---|---|
| account_access | 0.917 |
| card_issue | 0.757 |
| fraud_report | 0.500 |
| general | 0.828 |
| loan_inquiry | 0.960 |
| payment_dispute | 0.571 |

> Offline run: answers come from the deterministic fake-provider simulator, not a
> real model. These numbers show the eval pipeline working; they say nothing
> about real model quality.
