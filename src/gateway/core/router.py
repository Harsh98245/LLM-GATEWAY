"""Routes an alias to its providers: timeouts, retries, circuit breakers and fallback."""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any, TypeVar

from gateway.config import AliasConfig, ModelsConfig, Target
from gateway.core.circuit_breaker import BreakerBoard
from gateway.core.retries import RetriesExhaustedError, RetryPolicy, call_with_retries
from gateway.obs import metrics
from gateway.obs.tracing import span
from gateway.providers.base import (
    EmbeddingResponse,
    Provider,
    ProviderError,
    ProviderRequest,
    ProviderResponse,
    StreamEvent,
)

T = TypeVar("T")


class AliasNotFoundError(Exception):
    """The alias does not exist or is the wrong kind (chat vs embedding)."""


class NoTargetsAvailableError(Exception):
    """Every target failed or was skipped. ``all_open`` is True if only breakers blocked."""

    def __init__(self, alias: str, errors: list[str], all_open: bool) -> None:
        super().__init__(f"no provider available for {alias}: {'; '.join(errors)}")
        self.alias = alias
        self.errors = errors
        self.all_open = all_open


@dataclass
class RouteInfo:
    """Which target served the request and how many tries it took."""

    provider: str
    model: str
    attempts: int
    fallback_used: bool
    skipped: list[str] = field(default_factory=list)


class Router:
    """Sends requests for an alias to the first healthy target, falling back in order."""

    def __init__(
        self,
        models: ModelsConfig,
        providers: dict[str, Provider],
        breakers: BreakerBoard | None = None,
        retry: RetryPolicy | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self.models = models
        self.providers = providers
        self.breakers = breakers or BreakerBoard(on_change=metrics.set_breaker_state)
        self.retry = retry or RetryPolicy()
        self._rng = rng or random.Random(1234)

    def alias(self, name: str, kind: str) -> AliasConfig:
        """Return the alias config, or raise AliasNotFoundError."""
        cfg = self.models.aliases.get(name)
        if cfg is None or cfg.kind != kind:
            raise AliasNotFoundError(name)
        return cfg

    async def _run(
        self,
        alias: str,
        kind: str,
        call: Callable[[Provider, Target], Awaitable[T]],
    ) -> tuple[T, RouteInfo]:
        cfg = self.alias(alias, kind)
        errors: list[str] = []
        skipped: list[str] = []
        breaker_blocks = 0
        for index, target in enumerate(cfg.targets):
            provider = self.providers.get(target.provider)
            if provider is None:
                errors.append(f"{target.provider}: not configured")
                skipped.append(target.provider)
                continue
            breaker = self.breakers.get(target.provider)
            if not breaker.allow():
                errors.append(f"{target.provider}: circuit open")
                skipped.append(target.provider)
                breaker_blocks += 1
                continue

            async def attempt(p: Provider = provider, t: Target = target) -> T:
                started = time.perf_counter()
                breaker = self.breakers.get(p.name)
                with span("provider.call", provider=p.name, model=t.model):
                    try:
                        result = await asyncio.wait_for(call(p, t), timeout=p.timeout_s)
                    except TimeoutError as exc:
                        err = ProviderError("timeout", f"{p.name} timed out", retryable=True)
                        metrics.provider_error(p.name, err.kind)
                        breaker.record_failure()
                        raise err from exc
                    except ProviderError as exc:
                        metrics.provider_error(p.name, exc.kind)
                        if exc.kind != "invalid_request":
                            breaker.record_failure()
                        raise
                    finally:
                        metrics.observe_provider(p.name, t.model, time.perf_counter() - started)
                breaker.record_success()
                return result

            def can_continue(name: str = target.provider) -> bool:
                return self.breakers.get(name).allow()

            try:
                result, attempts = await call_with_retries(
                    attempt,
                    self.retry,
                    should_retry=lambda e: isinstance(e, ProviderError) and e.retryable,
                    retry_after=lambda e: e.retry_after if isinstance(e, ProviderError) else None,
                    can_continue=can_continue,
                    rng=self._rng,
                )
            except RetriesExhaustedError as exc:
                last = exc.last
                if isinstance(last, ProviderError) and not last.allows_fallback:
                    raise last from exc
                if not isinstance(last, ProviderError):
                    raise last from exc
                errors.append(f"{target.provider}: {last.kind}")
                continue
            if index > 0:
                metrics.FALLBACKS.labels(alias=alias).inc()
            return result, RouteInfo(target.provider, target.model, attempts, index > 0, skipped)
        all_open = breaker_blocks > 0 and breaker_blocks == len(skipped) == len(errors)
        raise NoTargetsAvailableError(alias, errors, all_open)

    def build_request(self, alias: str, base: ProviderRequest, target: Target) -> ProviderRequest:
        """Copy the request for a target: set its model and merge the alias params."""
        params: dict[str, Any] = {**self.models.aliases[alias].params, **base.params}
        return replace(base, model=target.model, params=params)

    async def chat(self, alias: str, req: ProviderRequest) -> tuple[ProviderResponse, RouteInfo]:
        """Send a chat request through the alias's fallback chain."""
        return await self._run(
            alias, "chat", lambda p, t: p.chat(self.build_request(alias, req, t))
        )

    async def embed(self, alias: str, inputs: list[str]) -> tuple[EmbeddingResponse, RouteInfo]:
        """Embed inputs through the alias's fallback chain."""
        return await self._run(alias, "embedding", lambda p, t: p.embed(t.model, inputs))

    async def stream(
        self, alias: str, req: ProviderRequest
    ) -> tuple[AsyncIterator[StreamEvent], RouteInfo]:
        """Open a stream. Fallback applies only until the first event has arrived."""

        async def open_stream(
            p: Provider, t: Target
        ) -> tuple[StreamEvent, AsyncIterator[StreamEvent]]:
            iterator = p.stream(self.build_request(alias, req, t)).__aiter__()
            first = await iterator.__anext__()
            return first, iterator

        (first, rest), info = await self._run(alias, "chat", open_stream)

        async def chained() -> AsyncIterator[StreamEvent]:
            yield first
            async for event in rest:
                yield event

        return chained(), info

    def target_live(self, alias: str) -> bool:
        """True if the alias routes to a live (billed) provider."""
        return self.models.is_live_alias(alias)

    async def aclose(self) -> None:
        """Close every provider client."""
        for provider in self.providers.values():
            await provider.aclose()
