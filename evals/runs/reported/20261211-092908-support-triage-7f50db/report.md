# Eval run `20261211-092908-support-triage-7f50db`

Classify synthetic support tickets into six categories and a priority, replying in JSON. Includes deliberately ambiguous tickets that mention two categories.

| | |
|---|---|
| Eval | `support-triage` (triage) |
| Prompt | support-triage@1.2.0 |
| Models | fake-primary/fake-large |
| Providers | fake (deterministic simulator) |
| Dataset | `datasets/golden/support_triage.jsonl` (78 examples, sha256 `40bd132d0671`) |
| Gateway | in-process |
| Commit | `9633c096ea6e` |
| Started | 2026-12-11T09:29:08.970029+00:00 (2.84 s) |

## Metrics

| Metric | Value | 95% CI | n |
|---|---|---|---|
| accuracy | 0.0% | [0.0%, 0.0%] | 78 |
| json_valid_rate | 0.0% | [0.0%, 0.0%] | 78 |
| priority_accuracy | 0.0% | [0.0%, 0.0%] | 78 |
| schema_valid_rate | 0.0% | [0.0%, 0.0%] | 78 |
| macro_f1 | 0.0% |  | 78 |
| latency_p50_ms | 212 ms |  | 78 |
| latency_p95_ms | 326 ms |  | 78 |
| error_rate | 0.0% |  | 78 |
| cost_total_usd | $0.031226 |  | 78 |
| cost_per_item_usd | $0.000400 |  | 78 |
| tokens_total | 5417 |  | 78 |
| judge_cost_total_usd | $0.000000 |  | 78 |

## Per-class F1

| Class | F1 |
|---|---|
| account_access | 0.000 |
| card_issue | 0.000 |
| fraud_report | 0.000 |
| general | 0.000 |
| loan_inquiry | 0.000 |
| payment_dispute | 0.000 |

> Offline run: answers come from the deterministic fake-provider simulator, not a
> real model. These numbers show the eval pipeline working; they say nothing
> about real model quality.
