# Eval run `20261211-092906-support-triage-b098cb`

Classify synthetic support tickets into six categories and a priority, replying in JSON. Includes deliberately ambiguous tickets that mention two categories.

| | |
|---|---|
| Eval | `support-triage` (triage) |
| Prompt | support-triage@1.0.0 |
| Models | fake-primary/fake-large |
| Providers | fake (deterministic simulator) |
| Dataset | `datasets/golden/support_triage.jsonl` (78 examples, sha256 `40bd132d0671`) |
| Gateway | in-process |
| Commit | `9633c096ea6e` |
| Started | 2026-12-11T09:29:06.291889+00:00 (2.65 s) |

## Metrics

| Metric | Value | 95% CI | n |
|---|---|---|---|
| accuracy | 73.1% | [62.8%, 82.1%] | 78 |
| json_valid_rate | 100.0% | [100.0%, 100.0%] | 78 |
| priority_accuracy | 74.4% | [64.1%, 83.3%] | 78 |
| schema_valid_rate | 100.0% | [100.0%, 100.0%] | 78 |
| macro_f1 | 72.0% |  | 78 |
| latency_p50_ms | 208 ms |  | 78 |
| latency_p95_ms | 255 ms |  | 78 |
| error_rate | 0.0% |  | 78 |
| cost_total_usd | $0.043706 |  | 78 |
| cost_per_item_usd | $0.000560 |  | 78 |
| tokens_total | 10721 |  | 78 |
| judge_cost_total_usd | $0.000000 |  | 78 |

## Per-class F1

| Class | F1 |
|---|---|
| account_access | 0.833 |
| card_issue | 0.722 |
| fraud_report | 0.500 |
| general | 0.759 |
| loan_inquiry | 0.960 |
| payment_dispute | 0.545 |

> Offline run: answers come from the deterministic fake-provider simulator, not a
> real model. These numbers show the eval pipeline working; they say nothing
> about real model quality.
