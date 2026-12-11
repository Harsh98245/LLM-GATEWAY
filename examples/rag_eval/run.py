"""Example: evaluate a RAG pipeline (retrieval + grounded answers) through the gateway.

Uses the same task evalkit runs in CI, but shows the moving parts explicitly: embed the
corpus with the gateway, retrieve top-k by cosine similarity, answer with the
``rag-answer`` prompt, then score recall@k, faithfulness and answer F1.

    uv run python -m examples.rag_eval.run                 # in-process gateway, fake providers
    uv run python -m examples.rag_eval.run --prompt rag-answer@1.1.0   # the ungrounded draft

The fictional corpus and questions are in datasets/rag_demo/.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from evalkit.definitions import load_definition
from evalkit.report import fmt
from evalkit.runner import run_definition
from evalkit.target import open_target

SHOWN = ("recall_at_k", "mrr", "faithfulness", "answer_f1", "abstention_accuracy", "judge_score")


async def main_async(prompt: str | None, base_url: str | None, limit: int | None) -> int:
    """Run the RAG eval and print the headline metrics."""
    definition = load_definition("rag-answer")
    async with open_target(base_url) as target:
        items, summary, _ = await run_definition(
            definition, target, limit=limit, prompt_override=prompt
        )
    print(f"prompt: {prompt or definition.target.prompt}   examples: {len(items)}")
    for name in SHOWN:
        m = summary["metrics"].get(name)
        if m:
            ci = m.get("ci95") or [None, None]
            interval = f"{fmt(name, ci[0])} .. {fmt(name, ci[1])}"
            print(f"  {name:<22} {fmt(name, m['value']):>8}   95% CI {interval}")
    worst = sorted(
        (i for i in items if i.scores.get("faithfulness") is not None),
        key=lambda i: i.scores["faithfulness"] or 0,
    )[:3]
    print("least grounded answers:")
    for i in worst:
        print(f"  {i.id}: faithfulness={i.scores['faithfulness']:.2f}  {(i.output or '')[:90]}")
    return 0


def main() -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--prompt", default=None, help="e.g. rag-answer@1.1.0")
    parser.add_argument("--base-url", default=None, help="running gateway (default: in-process)")
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args()
    return asyncio.run(main_async(args.prompt, args.base_url, args.limit))


if __name__ == "__main__":
    sys.exit(main())
