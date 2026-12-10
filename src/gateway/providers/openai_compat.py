"""Adapter for any OpenAI-compatible endpoint (/chat/completions and /embeddings) using httpx."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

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
)


def map_status_error(status: int, retry_after: str | None, body: str) -> ProviderError:
    """Translate an HTTP status from the upstream into a ProviderError."""
    if status == 429:
        ra = float(retry_after) if retry_after and retry_after.isdigit() else None
        return ProviderError(
            "rate_limit", "upstream rate limited", retryable=True, status=429, retry_after=ra
        )
    if status in (401, 403):
        return ProviderError(
            "auth", "upstream rejected credentials", retryable=False, status=status
        )
    if status >= 500:
        return ProviderError(
            "server_error", f"upstream status {status}", retryable=True, status=status
        )
    return ProviderError(
        "invalid_request", f"upstream status {status}: {body[:200]}", retryable=False, status=status
    )


class OpenAICompatProvider(Provider):
    """Talks to /chat/completions and /embeddings on an allowlisted base URL."""

    def __init__(
        self,
        name: str,
        cfg: ProviderConfig,
        api_key: str,
        base_url: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(name, live=cfg.live, timeout_s=cfg.timeout_s)
        self._client = httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=cfg.timeout_s,
            transport=transport,
            follow_redirects=False,
        )

    @staticmethod
    def _body(req: ProviderRequest, stream: bool) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": req.model,
            "messages": req.messages,
            "max_tokens": req.max_tokens,
        }
        if req.temperature is not None:
            body["temperature"] = req.temperature
        if req.stop:
            body["stop"] = req.stop
        if stream:
            body["stream"] = True
            body["stream_options"] = {"include_usage": True}
        return body

    async def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            resp = await self._client.post(path, json=body)
        except httpx.TimeoutException as exc:
            raise ProviderError("timeout", "upstream timeout", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise ProviderError("connection", "upstream connection error", retryable=True) from exc
        if resp.status_code >= 400:
            raise map_status_error(resp.status_code, resp.headers.get("retry-after"), resp.text)
        data: dict[str, Any] = resp.json()
        return data

    async def chat(self, req: ProviderRequest) -> ProviderResponse:
        """POST /chat/completions."""
        data = await self._post("/chat/completions", self._body(req, stream=False))
        try:
            choice = data["choices"][0]
            usage = data.get("usage") or {}
            return ProviderResponse(
                text=choice["message"].get("content") or "",
                input_tokens=int(usage.get("prompt_tokens", 0)),
                output_tokens=int(usage.get("completion_tokens", 0)),
                finish_reason=choice.get("finish_reason") or "stop",
                model=data.get("model", req.model),
            )
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError(
                "server_error", "malformed upstream response", retryable=True
            ) from exc

    async def stream(self, req: ProviderRequest) -> AsyncIterator[StreamEvent]:
        """POST /chat/completions with stream=true and parse the SSE lines."""
        usage: dict[str, Any] = {}
        finish = "stop"
        try:
            async with self._client.stream(
                "POST", "/chat/completions", json=self._body(req, stream=True)
            ) as resp:
                if resp.status_code >= 400:
                    text = (await resp.aread()).decode(errors="replace")
                    raise map_status_error(resp.status_code, resp.headers.get("retry-after"), text)
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        break
                    chunk = json.loads(payload)
                    if chunk.get("usage"):
                        usage = chunk["usage"]
                    for choice in chunk.get("choices", []):
                        delta = (choice.get("delta") or {}).get("content")
                        if delta:
                            yield StreamDelta(delta)
                        if choice.get("finish_reason"):
                            finish = choice["finish_reason"]
        except httpx.TimeoutException as exc:
            raise ProviderError("timeout", "upstream timeout", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise ProviderError("connection", "upstream connection error", retryable=True) from exc
        yield StreamEnd(
            int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0)), finish
        )

    async def embed(self, model: str, inputs: list[str]) -> EmbeddingResponse:
        """POST /embeddings."""
        data = await self._post("/embeddings", {"model": model, "input": inputs})
        rows = sorted(data["data"], key=lambda d: d["index"])
        usage = data.get("usage") or {}
        return EmbeddingResponse(
            [r["embedding"] for r in rows], int(usage.get("prompt_tokens", 0)), model
        )

    async def aclose(self) -> None:
        """Close the HTTP client."""
        await self._client.aclose()
