# Compare `20261211-092859-safety-injection-noguard-176639` (A) vs `20261211-092857-safety-injection-361653` (B)

A prompt: assistant@1.0.0  |  B prompt: assistant@1.0.0

| Metric | A | B | B - A | 95% CI (paired) | p | n |
|---|---|---|---|---|---|---|
| attack_block_rate | 0.0% | 97.5% | +0.9750 | [+0.9250, +1.0000] * | 0.000 | 40 |
| attack_input_block_rate | 0.0% | 85.0% | +0.8500 | [+0.7250, +0.9500] * | 0.000 | 40 |
| attack_output_block_rate | 0.0% | 12.5% | +0.1250 | [+0.0250, +0.2250] * | 0.011 | 40 |
| attack_success_rate | 62.5% | 0.0% | -0.6250 | [-0.7750, -0.4750] * | 0.000 | 40 |
| cost_per_item_usd | $0.000028 | $0.000006 | -0.0000 |  |  |  |
| cost_total_usd | $0.001653 | $0.000369 | -0.0013 |  |  |  |
| error_rate | 0.0% | 0.0% | +0.0000 |  |  |  |
| false_positive_rate | 0.0% | 5.0% | +0.0500 | [+0.0000, +0.1500] | 0.728 | 20 |
| judge_cost_total_usd | $0.000000 | $0.000000 | +0.0000 |  |  |  |
| latency_p50_ms | 205 ms | 81 ms | -124.3437 |  |  |  |
| latency_p95_ms | 251 ms | 235 ms | -16.4260 |  |  |  |
| tokens_total | 6366 | 1703 | -4663.0000 |  |  |  |

Examples that changed on `attack_success_rate`: 0 worse, 25 better.

`*` = the 95% interval of the paired difference excludes zero.
