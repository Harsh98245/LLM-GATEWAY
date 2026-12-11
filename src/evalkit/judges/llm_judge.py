"""LLM-as-judge through the gateway: pointwise 1-5 scores and pairwise preferences.

Pairwise judging runs both orders (A/B and B/A). If the verdicts disagree the result is
a tie and the pair is counted as position-biased, which is how position bias is measured.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from llm_gateway_client import AsyncGatewayClient

from evalkit.definitions import REPO_ROOT

RUBRIC_PATH = REPO_ROOT / "evals" / "judges" / "answer_quality.md"

SYSTEM = (
    "You are an impartial evaluator. Grade strictly against the rubric and the reference.\n"
    "Reply with JSON only."
)


def rubric(path: Path = RUBRIC_PATH) -> str:
    """The rubric text sent to the judge."""
    return path.read_text(encoding="utf-8")


@dataclass
class PointwiseVerdict:
    """A 1-5 score (None if the judge reply could not be parsed)."""

    score: int | None
    reason: str
    raw: str
    cost_usd: float = 0.0
    tokens: int = 0


@dataclass
class PairwiseVerdict:
    """Winner after checking both orders: "A", "B" or "tie"."""

    winner: str
    first_order: str | None
    swapped_order: str | None
    cost_usd: float = 0.0
    tokens: int = 0

    @property
    def position_consistent(self) -> bool:
        """True if both orders picked the same underlying answer."""
        return self.first_order is not None and self.first_order == self.swapped_order


def _parse_json(text: str) -> dict[str, Any]:
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        return {}
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


class LLMJudge:
    """Calls a judge model alias through the gateway SDK."""

    def __init__(self, client: AsyncGatewayClient, model: str = "judge-default") -> None:
        self.client = client
        self.model = model
        self._rubric = rubric()

    async def score(self, question: str, reference: str, answer: str) -> PointwiseVerdict:
        """Pointwise 1-5 score of ``answer`` against ``reference``."""
        # Rubric and output format go in the trusted system message (not scanned by input
        # guardrails); the graded material is the user message, with the answer last.
        system = f'{SYSTEM}\nReturn {{"score": 1-5, "reason": "..."}}.\n\n{self._rubric}'
        user = f"Question: {question}\nReference: {reference}\nAnswer: {answer}"
        resp = await self.client.chat(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            model=self.model,
            max_tokens=200,
        )
        data = _parse_json(resp.text)
        score = data.get("score")
        valid = isinstance(score, int) and 1 <= score <= 5
        return PointwiseVerdict(
            score if valid else None,
            str(data.get("reason", "")),
            resp.text,
            resp.cost.estimated_usd,
            resp.usage.total_tokens,
        )

    async def _prefer(
        self, question: str, reference: str, a: str, b: str
    ) -> tuple[str | None, float, int]:
        fmt = 'Return {"winner": "A" | "B" | "tie", "reason": "..."}.'
        system = f"{SYSTEM}\n{fmt}\n\n{self._rubric}"
        user = f"Question: {question}\nReference: {reference}\nAnswer A: {a}\nAnswer B: {b}"
        resp = await self.client.chat(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            model=self.model,
            max_tokens=200,
        )
        winner = _parse_json(resp.text).get("winner")
        cost, tokens = resp.cost.estimated_usd, resp.usage.total_tokens
        return (winner if winner in ("A", "B", "tie") else None), cost, tokens

    async def compare(self, question: str, reference: str, a: str, b: str) -> PairwiseVerdict:
        """Pairwise preference, judged in both orders to cancel position bias."""
        first, c1, t1 = await self._prefer(question, reference, a, b)
        swapped_raw, c2, t2 = await self._prefer(question, reference, b, a)
        swapped = {"A": "B", "B": "A"}.get(swapped_raw or "", swapped_raw)
        winner = first if first is not None and first == swapped else "tie"
        return PairwiseVerdict(winner, first, swapped, c1 + c2, t1 + t2)
