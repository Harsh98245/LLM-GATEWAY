"""Asynchronous client (same API as GatewayClient, with ``await``)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable
from typing import Any

import httpx

from ._core import (
    DEFAULT_TIMEOUT_S,
    RetryConfig,
    SSEParser,
    TokenState,
    chat_body,
    is_retryable,
    key_prefix,
    new_idempotency_key,
)
from .client import USER_AGENT, _json
from .errors import ConnectionFailedError, error_from_response
from .models import ChatResponse, EmbeddingsResponse, FeedbackResponse, StreamEvent


class AsyncGatewayClient:
    """Async client for the gateway. Safe to share between tasks."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        auth: str = "token",
        scope: str | None = None,
        timeout: float = DEFAULT_TIMEOUT_S,
        retry: RetryConfig | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if auth not in ("token", "api_key"):
            raise ValueError("auth must be 'token' or 'api_key'")
        self.api_key = api_key
        self.auth = auth
        self.scope = scope
        self.retry = retry or RetryConfig()
        self._token = TokenState()
        self._token_lock = asyncio.Lock()
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            transport=transport,
            headers={"User-Agent": USER_AGENT},
        )

    async def aclose(self) -> None:
        """Close the HTTP connection pool."""
        await self._http.aclose()

    async def __aenter__(self) -> AsyncGatewayClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def _auth_header(self) -> dict[str, str]:
        if self.auth == "api_key":
            return {"Authorization": f"Bearer {self.api_key}"}
        async with self._token_lock:  # one refresh at a time, shared by all tasks
            if not self._token.valid():
                body: dict[str, Any] = {
                    "client_id": key_prefix(self.api_key),
                    "client_secret": self.api_key,
                }
                if self.scope:
                    body["scope"] = self.scope
                r = await self._send("POST", "/v1/auth/token", json=body, auth=False)
                self._token.update(r.json())
        return {"Authorization": f"Bearer {self._token.token}"}

    async def _send(
        self,
        method: str,
        path: str,
        *,
        auth: bool = True,
        headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        attempt = 0
        refreshed = False
        while True:
            attempt += 1
            try:
                h = {**(await self._auth_header() if auth else {}), **(headers or {})}
                r = await self._http.request(method, path, headers=h, **kwargs)
                if r.status_code < 400:
                    return r
                err = error_from_response(r.status_code, _json(r), dict(r.headers))
            except httpx.TransportError as exc:
                err = ConnectionFailedError(0, "connection-failed", str(exc) or type(exc).__name__)
            if err.status == 401 and auth and self.auth == "token" and not refreshed:
                self._token.clear()
                refreshed = True
                continue
            delay = self.retry.delay(attempt, err.retry_after) if is_retryable(err) else None
            if delay is None or attempt > self.retry.max_retries:
                raise err
            await asyncio.sleep(delay)

    async def chat(
        self,
        messages: Iterable[dict[str, str]] | None = None,
        *,
        prompt: str | None = None,
        variables: dict[str, Any] | None = None,
        model: str | None = None,
        idempotency_key: str | None = None,
        **params: Any,
    ) -> ChatResponse:
        """POST /v1/chat (see GatewayClient.chat)."""
        body = chat_body(messages, prompt, variables, model, False, params)
        key = idempotency_key or new_idempotency_key()
        r = await self._send("POST", "/v1/chat", json=body, headers={"Idempotency-Key": key})
        return ChatResponse.model_validate(r.json())

    async def chat_stream(
        self,
        messages: Iterable[dict[str, str]] | None = None,
        *,
        prompt: str | None = None,
        variables: dict[str, Any] | None = None,
        model: str | None = None,
        **params: Any,
    ) -> AsyncIterator[StreamEvent]:
        """Stream a chat as events (see GatewayClient.chat_stream)."""
        body = chat_body(messages, prompt, variables, model, True, params)
        headers = await self._auth_header()
        async with self._http.stream("POST", "/v1/chat", json=body, headers=headers) as r:
            if r.status_code >= 400:
                await r.aread()
                raise error_from_response(r.status_code, _json(r), dict(r.headers))
            parser = SSEParser()
            async for line in r.aiter_lines():
                event = parser.feed_line(line)
                if event is None:
                    continue
                yield event
                if event.event == "error":
                    raise error_from_response(int(event.data.get("status", 502)), event.data)

    async def embeddings(
        self, inputs: list[str] | str, model: str = "embed-default"
    ) -> EmbeddingsResponse:
        """POST /v1/embeddings."""
        r = await self._send("POST", "/v1/embeddings", json={"model": model, "input": inputs})
        return EmbeddingsResponse.model_validate(r.json())

    async def models(self) -> list[dict[str, Any]]:
        """GET /v1/models."""
        data: list[dict[str, Any]] = (await self._send("GET", "/v1/models")).json()["data"]
        return data

    async def usage(self, days: int = 7) -> dict[str, Any]:
        """GET /v1/usage."""
        data: dict[str, Any] = (await self._send("GET", "/v1/usage", params={"days": days})).json()
        return data

    async def feedback(
        self,
        request_id: str,
        rating: str,
        comment: str = "",
    ) -> FeedbackResponse:
        """POST /v1/feedback: rate a response "up" or "down" (down queues it for review)."""
        body = {"request_id": request_id, "rating": rating, "comment": comment}
        r = await self._send(
            "POST", "/v1/feedback", json={k: v for k, v in body.items() if v is not None}
        )
        return FeedbackResponse.model_validate(r.json())
