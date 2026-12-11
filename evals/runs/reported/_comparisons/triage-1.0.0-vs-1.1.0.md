# Compare `20261211-092906-support-triage-b098cb` (A) vs `20261211-092903-support-triage-a45af3` (B)

A prompt: support-triage@1.0.0  |  B prompt: support-triage@1.1.0

| Metric | A | B | B - A | 95% CI (paired) | p | n |
|---|---|---|---|---|---|---|
| accuracy | 73.1% | 76.9% | +0.0385 | [+0.0000, +0.0897] | 0.109 | 78 |
| cost_per_item_usd | $0.000560 | $0.000748 | +0.0002 |  |  |  |
| cost_total_usd | $0.043706 | $0.058360 | +0.0147 |  |  |  |
| error_rate | 0.0% | 0.0% | +0.0000 |  |  |  |
| json_valid_rate | 100.0% | 100.0% | +0.0000 | [+0.0000, +0.0000] | 1.000 | 78 |
| judge_cost_total_usd | $0.000000 | $0.000000 | +0.0000 |  |  |  |
| latency_p50_ms | 208 ms | 216 ms | +7.9022 |  |  |  |
| latency_p95_ms | 255 ms | 256 ms | +0.9143 |  |  |  |
| macro_f1 | 72.0% | 75.5% | +0.0355 |  |  |  |
| priority_accuracy | 74.4% | 75.6% | +0.0128 | [+0.0000, +0.0385] | 0.746 | 78 |
| schema_valid_rate | 100.0% | 100.0% | +0.0000 | [+0.0000, +0.0000] | 1.000 | 78 |
| tokens_total | 10721 | 18052 | +7331.0000 |  |  |  |

Examples that changed on `accuracy`: 0 worse, 3 better.

`*` = the 95% interval of the paired difference excludes zero.
