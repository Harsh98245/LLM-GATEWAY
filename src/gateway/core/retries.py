"""Retries with exponential backoff and full jitter."""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class RetryPolicy:
    """How many attempts to make and how long to wait between them."""

    max_attempts: int = 3
    base_delay_s: float = 0.1
    max_delay_s: float = 2.0

    def backoff(self, attempt: int, rng: random.Random) -> float:
        """Full-jitter delay before attempt ``attempt + 1`` (attempt counts from 1)."""
        cap = min(self.max_delay_s, self.base_delay_s * (2 ** (attempt - 1)))
        return rng.uniform(0, cap)


class RetriesExhaustedError(Exception):
    """All attempts failed; ``last`` is the final exception."""

    def __init__(self, last: Exception, attempts: int) -> None:
        super().__init__(str(last))
        self.last = last
        self.attempts = attempts


async def call_with_retries[T](
    fn: Callable[[], Awaitable[T]],
    policy: RetryPolicy,
    *,
    should_retry: Callable[[Exception], bool],
    retry_after: Callable[[Exception], float | None] = lambda _e: None,
    can_continue: Callable[[], bool] = lambda: True,
    rng: random.Random | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> tuple[T, int]:
    """Call ``fn`` until it succeeds. Returns (result, attempts).

    Stops early if the error is not retryable, if ``can_continue`` says no (for example a
    circuit breaker opened), or if the server asks to wait longer than ``max_delay_s``.
    Raises RetriesExhaustedError wrapping the last error.
    """
    rng = rng or random.Random()
    attempt = 0
    while True:
        attempt += 1
        try:
            return await fn(), attempt
        except Exception as exc:
            if attempt >= policy.max_attempts or not should_retry(exc) or not can_continue():
                raise RetriesExhaustedError(exc, attempt) from exc
            wait = retry_after(exc)
            if wait is not None and wait > policy.max_delay_s:
                raise RetriesExhaustedError(exc, attempt) from exc
            await sleep(wait if wait is not None else policy.backoff(attempt, rng))
