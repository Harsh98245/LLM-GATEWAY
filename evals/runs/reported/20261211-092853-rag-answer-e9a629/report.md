# Eval run `20261211-092853-rag-answer-e9a629`

Retrieval-augmented answers over a 30-document fictional policy corpus: embeddings through the gateway, top-3 retrieval, grounded answer with the rag-answer prompt. Six questions are unanswerable from the corpus and should be declined.

| | |
|---|---|
| Eval | `rag-answer` (rag) |
| Prompt | rag-answer@1.0.0 |
| Models | fake-primary/fake-large |
| Providers | fake (deterministic simulator) |
| Dataset | `datasets/rag_demo/qa.jsonl` (40 examples, sha256 `d0aa40d923c3`) |
| Gateway | in-process |
| Commit | `9633c096ea6e` |
| Started | 2026-12-11T09:28:53.693369+00:00 (4.01 s) |

## Metrics

| Metric | Value | 95% CI | n |
|---|---|---|---|
| abstention_accuracy | 83.3% | [50.0%, 100.0%] | 6 |
| answer_f1 | 63.7% | [53.8%, 73.0%] | 34 |
| faithfulness | 94.3% | [88.6%, 98.6%] | 35 |
| judge_score | 3.500 | [3.088, 3.882] | 34 |
| mrr | 95.6% | [89.7%, 100.0%] | 34 |
| recall_at_k | 100.0% | [100.0%, 100.0%] | 34 |
| latency_p50_ms | 210 ms |  | 40 |
| latency_p95_ms | 257 ms |  | 40 |
| error_rate | 0.0% |  | 40 |
| cost_total_usd | $0.018998 |  | 40 |
| cost_per_item_usd | $0.000475 |  | 40 |
| tokens_total | 6383 |  | 40 |
| judge_cost_total_usd | $0.030506 |  | 40 |

> Offline run: answers come from the deterministic fake-provider simulator, not a
> real model. These numbers show the eval pipeline working; they say nothing
> about real model quality.
