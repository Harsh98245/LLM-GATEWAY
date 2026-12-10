"""Anthropic Claude adapter (official ``anthropic`` SDK, Messages API).

Notes:
* SDK 2.x sends API version 2026-10-21, which rejects temperature/top_p/top_k, so the
  adapter never sends sampling parameters.
* The gateway does its own retries and fallback, so the SDK's retries are disabled.
* Alias params supported: ``effort`` (output_config.effort) and ``refusal_fallbacks``
  (server-side refusal fallback, beta ``server-side-fallback-2026-07-01``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import anthropic

from gateway.config import ProviderConfig
from gateway.providers.base import (
    EmbeddingResponse,
    ErrorKind,
    Provider,
    ProviderError,
    ProviderRequest,
    ProviderResponse,
    StreamDelta,
    StreamEnd,
    StreamEvent,
    split_system,
)

_FINISH = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "refusal": "refusal",
}


def map_anthropic_error(exc: Exception) -> ProviderError:
    """Translate SDK exceptions into ProviderError with the right retry semantics."""
    if isinstance(exc, anthropic.APITimeoutError):
        return ProviderError("timeout", "anthropic timeout", retryable=True)
    if isinstance(exc, anthropic.APIConnectionError):
        return ProviderError("connection", "anthropic connection error", retryable=True)
    if isinstance(exc, anthropic.RateLimitError):
        retry_after = exc.response.headers.get("retry-after")
        return ProviderError(
            "rate_limit",
            "anthropic rate limited",
            retryable=True,
            status=429,
            retry_after=float(retry_after) if retry_after and retry_after.isdigit() else None,
        )
    if isinstance(exc, anthropic.AuthenticationError | anthropic.PermissionDeniedError):
        return ProviderError("auth", "anthropic rejected credentials", retryable=False, status=401)
    if isinstance(exc, anthropic.BadRequestError):
        return ProviderError(
            "invalid_request", f"anthropic: {exc.message}", retryable=False, status=400
        )
    if isinstance(exc, anthropic.APIStatusError):
        status = exc.status_code
        retryable = status >= 500 or status in (408, 409)
        kind: ErrorKind = "server_error" if status >= 500 else "invalid_request"
        return ProviderError(kind, f"anthropic status {status}", retryable=retryable, status=status)
    return ProviderError("server_error", f"anthropic: {type(exc).__name__}", retryable=True)


class AnthropicProvider(Provider):
    """Calls Claude through the Messages API."""

    def __init__(self, name: str, cfg: ProviderConfig, api_key: str, base_url: str) -> None:
        super().__init__(name, live=True, timeout_s=cfg.timeout_s)
        self._client = anthropic.AsyncAnthropic(
            api_key=api_key, base_url=base_url, max_retries=0, timeout=cfg.timeout_s
        )

    def _kwargs(self, req: ProviderRequest) -> dict[str, Any]:
        system, messages = split_system(req.messages)
        kwargs: dict[str, Any] = {
            "model": req.model,
            "max_tokens": req.max_tokens,
            "messages": messages,
        }
        if system:
            kwargs["system"] = system
        if req.stop:
            kwargs["stop_sequences"] = req.stop
        if effort := req.params.get("effort"):
            kwargs["output_config"] = {"effort": effort}
        return kwargs

    async def chat(self, req: ProviderRequest) -> ProviderResponse:
        """Send one Messages API request."""
        kwargs = self._kwargs(req)
        try:
            if req.params.get("refusal_fallbacks"):
                msg: Any = await self._client.beta.messages.create(
                    **kwargs,
                    betas=["server-side-fallback-2026-07-01"],
                    fallbacks=req.params["refusal_fallbacks"],
                )
            else:
                msg = await self._client.messages.create(**kwargs)
        except anthropic.AnthropicError as exc:
            raise map_anthropic_error(exc) from exc
        text = "".join(b.text for b in msg.content if b.type == "text")
        return ProviderResponse(
            text=text,
            input_tokens=msg.usage.input_tokens,
            output_tokens=msg.usage.output_tokens,
            finish_reason=_FINISH.get(msg.stop_reason or "", msg.stop_reason or "stop"),
            model=msg.model,
        )

    async def stream(self, req: ProviderRequest) -> AsyncIterator[StreamEvent]:
        """Stream text deltas, then usage from the final message."""
        try:
            async with self._client.messages.stream(**self._kwargs(req)) as s:
                async for text in s.text_stream:
                    yield StreamDelta(text)
                final = await s.get_final_message()
        except anthropic.AnthropicError as exc:
            raise map_anthropic_error(exc) from exc
        yield StreamEnd(
            final.usage.input_tokens,
            final.usage.output_tokens,
            _FINISH.get(final.stop_reason or "", "stop"),
        )

    async def embed(self, model: str, inputs: list[str]) -> EmbeddingResponse:
        """Anthropic has no embeddings endpoint; route embedding aliases elsewhere."""
        raise ProviderError(
            "invalid_request", "Anthropic does not offer embeddings", retryable=False, status=400
        )

    async def aclose(self) -> None:
        """Close the SDK client."""
        await self._client.close()
