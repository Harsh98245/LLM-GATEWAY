# Gate FAILED: `support-triage`

Run `20261211-092908-support-triage-7f50db` against baseline `20261211-092903-support-triage-a45af3`.

| Status | Metric | Rule | Detail | Paired 95% CI vs baseline |
|---|---|---|---|---|
| FAIL | accuracy | min | 0.0000 < min 0.7 | [-0.8590, -0.6667] |
| FAIL | accuracy | max_drop | drop +0.7692 vs baseline 0.7692 (allowed 0.03) | [-0.8590, -0.6667] |
| FAIL | macro_f1 | min | 0.0000 < min 0.7 |  |
| FAIL | macro_f1 | max_drop | drop +0.7554 vs baseline 0.7554 (allowed 0.05) |  |
| FAIL | json_valid_rate | min | 0.0000 < min 0.98 | [-1.0000, -1.0000] |
| FAIL | schema_valid_rate | min | 0.0000 < min 0.98 | [-1.0000, -1.0000] |
| PASS | error_rate | max | 0.0000 <= max 0.02 |  |
| WARN | latency_p95_ms | max_increase_pct | +27.5% vs baseline 255.6630 (allowed +25.0%) |  |
| PASS | cost_per_item_usd | max_increase_pct | -46.5% vs baseline 0.0007 (allowed +20.0%) |  |
