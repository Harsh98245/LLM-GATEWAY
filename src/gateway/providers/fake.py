"""Fake provider: simulated latency, injected errors, an outage switch, and simulated replies."""

from __future__ import annotations

import asyncio
import random
from collections import deque
from collections.abc import AsyncIterator

from gateway.config import ProviderConfig
from gateway.providers.base import (
    EmbeddingResponse,
    Provider,
    ProviderError,
    ProviderRequest,
    ProviderResponse,
    StreamDelta,
    StreamEnd,
    StreamEvent,
    estimate_tokens,
)
from gateway.providers.simulator import hashed_embedding, simulate_reply


class FakeProvider(Provider):
    """A provider that never leaves the process. Used by tests, CI, load tests and the demo."""

    def __init__(
        self,
        name: str,
        cfg: ProviderConfig,
        *,
        latency_override_ms: int | None = None,
        error_rate_override: float | None = None,
    ) -> None:
        super().__init__(name, live=False, timeout_s=cfg.timeout_s)
        self.latency_ms = cfg.latency_ms if latency_override_ms is None else latency_override_ms
        self.jitter_ms = cfg.jitter_ms if latency_override_ms is None else 0
        self.error_rate = cfg.error_rate if error_rate_override is None else error_rate_override
        self.down = False
        self._rng = random.Random(cfg.seed)
        self.seen: deque[ProviderRequest] = deque(maxlen=100)

    def set_faults(
        self,
        *,
        down: bool | None = None,
        error_rate: float | None = None,
        latency_ms: int | None = None,
    ) -> None:
        """Change simulated faults at runtime (admin fault-injection endpoint, load tests)."""
        if down is not None:
            self.down = down
        if error_rate is not None:
            self.error_rate = error_rate
        if latency_ms is not None:
            self.latency_ms = latency_ms

    async def _simulate_io(self) -> None:
        delay = self.latency_ms + (self._rng.uniform(-self.jitter_ms, self.jitter_ms))
        if delay > 0:
            await asyncio.sleep(delay / 1000)
        if self.down:
            raise ProviderError("unavailable", f"{self.name} is down", retryable=True, status=503)
        if self.error_rate and self._rng.random() < self.error_rate:
            raise ProviderError(
                "server_error", f"{self.name} injected error", retryable=True, status=500
            )

    async def chat(self, req: ProviderRequest) -> ProviderResponse:
        """Return a simulated reply after the simulated latency."""
        self.seen.append(req)
        await self._simulate_io()
        text = simulate_reply(req.model, req.messages)
        out_tokens = estimate_tokens(text)
        finish = "stop"
        if out_tokens > req.max_tokens:
            text = text[: req.max_tokens * 4]
            out_tokens = req.max_tokens
            finish = "length"
        in_tokens = sum(estimate_tokens(m["content"]) for m in req.messages)
        return ProviderResponse(text, in_tokens, out_tokens, finish, req.model)

    async def stream(self, req: ProviderRequest) -> AsyncIterator[StreamEvent]:
        """Stream the simulated reply word by word."""
        resp = await self.chat(req)
        words = resp.text.split(" ")
        for i, word in enumerate(words):
            yield StreamDelta(word if i == 0 else " " + word)
            await asyncio.sleep(0)
        yield StreamEnd(resp.input_tokens, resp.output_tokens, resp.finish_reason)

    async def embed(self, model: str, inputs: list[str]) -> EmbeddingResponse:
        """Return hashed bag-of-words vectors."""
        await self._simulate_io()
        vectors = [hashed_embedding(t) for t in inputs]
        return EmbeddingResponse(vectors, sum(estimate_tokens(t) for t in inputs), model)
