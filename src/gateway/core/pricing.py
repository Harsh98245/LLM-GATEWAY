"""Cost estimates from the price table in configs/models.yaml (prices need manual verification)."""

from __future__ import annotations

from gateway.config import Price


def estimate_cost(price: Price, input_tokens: int, output_tokens: int) -> float:
    """USD cost of one call, e.g. 1000 in + 500 out at $2/$10 per Mtok = 0.007."""
    return round(
        input_tokens * price.input_per_mtok / 1e6 + output_tokens * price.output_per_mtok / 1e6, 8
    )


def worst_case_cost(price: Price, input_tokens: int, max_tokens: int) -> float:
    """Upper bound used to reserve spend before a call (assumes all max_tokens are used)."""
    return estimate_cost(price, input_tokens, max_tokens)


def to_micro_usd(usd: float) -> int:
    """Convert dollars to integer micro-dollars (used for exact counters in Redis)."""
    return round(usd * 1_000_000)
