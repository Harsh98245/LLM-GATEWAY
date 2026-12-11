# Eval run `20261211-092901-support-summary-9427cf`

Two-sentence hand-off summaries of synthetic support conversations, scored by word overlap with a reference and by the LLM judge (rubric in evals/judges/answer_quality.md).

| | |
|---|---|
| Eval | `support-summary` (summary) |
| Prompt | support-summary@1.0.0 |
| Models | fake-primary/fake-small |
| Providers | fake (deterministic simulator) |
| Dataset | `datasets/golden/support_summary.jsonl` (20 examples, sha256 `e91c2e21cf1c`) |
| Gateway | in-process |
| Commit | `9633c096ea6e` |
| Started | 2026-12-11T09:29:01.438826+00:00 (1.85 s) |

## Metrics

| Metric | Value | 95% CI | n |
|---|---|---|---|
| judge_score | 2.750 | [2.550, 2.900] | 20 |
| pii_free_rate | 100.0% | [100.0%, 100.0%] | 20 |
| rouge_l | 42.7% | [39.4%, 46.3%] | 20 |
| token_f1 | 45.2% | [41.5%, 49.2%] | 20 |
| latency_p50_ms | 224 ms |  | 20 |
| latency_p95_ms | 265 ms |  | 20 |
| error_rate | 0.0% |  | 20 |
| cost_total_usd | $0.000316 |  | 20 |
| cost_per_item_usd | $0.000016 |  | 20 |
| tokens_total | 1754 |  | 20 |
| judge_cost_total_usd | $0.018280 |  | 20 |

> Offline run: answers come from the deterministic fake-provider simulator, not a
> real model. These numbers show the eval pipeline working; they say nothing
> about real model quality.
