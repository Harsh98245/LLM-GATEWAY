"""Synchronous client."""

from __future__ import annotations

import time
from collections.abc import Iterable, Iterator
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
from .errors import ConnectionFailedError, GatewayError, error_from_response
from .models import ChatResponse, EmbeddingsResponse, FeedbackResponse, StreamEvent

USER_AGENT = "llm-gateway-client-python/0.1.0"


class GatewayClient:
    """Sync client for the gateway.

    ``auth="token"`` (default) exchanges the API key for a short-lived JWT and refreshes it;
    ``auth="api_key"`` sends the key on every request.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        auth: str = "token",
        scope: str | None = None,
        timeout: float = DEFAULT_TIMEOUT_S,
        retry: RetryConfig | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if auth not in ("token", "api_key"):
            raise ValueError("auth must be 'token' or 'api_key'")
        self.api_key = api_key
        self.auth = auth
        self.scope = scope
        self.retry = retry or RetryConfig()
        self._token = TokenState()
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            transport=transport,
            headers={"User-Agent": USER_AGENT},
        )

    # ----- lifecycle ---------------------------------------------------------------------
    def close(self) -> None:
        """Close the HTTP connection pool."""
        self._http.close()

    def __enter__(self) -> GatewayClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ----- auth --------------------------------------------------------------------------
    def _auth_header(self) -> dict[str, str]:
        if self.auth == "api_key":
            return {"Authorization": f"Bearer {self.api_key}"}
        if not self._token.valid():
            body: dict[str, Any] = {
                "client_id": key_prefix(self.api_key),
                "client_secret": self.api_key,
            }
            if self.scope:
                body["scope"] = self.scope
            r = self._send("POST", "/v1/auth/token", json=body, auth=False)
            self._token.update(r.json())
        return {"Authorization": f"Bearer {self._token.token}"}

    # ----- transport ---------------------------------------------------------------------
    def _send(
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
                h = {**(self._auth_header() if auth else {}), **(headers or {})}
                r = self._http.request(method, path, headers=h, **kwargs)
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
            time.sleep(delay)

    # ----- API ---------------------------------------------------------------------------
    def chat(
        self,
        messages: Iterable[dict[str, str]] | None = None,
        *,
        prompt: str | None = None,
        variables: dict[str, Any] | None = None,
        model: str | None = None,
        idempotency_key: str | None = None,
        **params: Any,
    ) -> ChatResponse:
        """POST /v1/chat. Extra keyword arguments (max_tokens, cache, user...) are passed on.

        An Idempotency-Key is generated automatically so retries never double-charge.
        """
        body = chat_body(messages, prompt, variables, model, False, params)
        key = idempotency_key or new_idempotency_key()
        r = self._send("POST", "/v1/chat", json=body, headers={"Idempotency-Key": key})
        return ChatResponse.model_validate(r.json())

    def chat_stream(
        self,
        messages: Iterable[dict[str, str]] | None = None,
        *,
        prompt: str | None = None,
        variables: dict[str, Any] | None = None,
        model: str | None = None,
        **params: Any,
    ) -> Iterator[StreamEvent]:
        """Stream a chat as events. Errors before the first event raise; later ones arrive
        as an ``error`` event (and are raised after it is yielded)."""
        body = chat_body(messages, prompt, variables, model, True, params)
        with self._http.stream("POST", "/v1/chat", json=body, headers=self._auth_header()) as r:
            if r.status_code >= 400:
                r.read()
                raise error_from_response(r.status_code, _json(r), dict(r.headers))
            parser = SSEParser()
            for line in r.iter_lines():
                event = parser.feed_line(line)
                if event is None:
                    continue
                yield event
                if event.event == "error":
                    raise error_from_response(int(event.data.get("status", 502)), event.data)

    def embeddings(
        self, inputs: list[str] | str, model: str = "embed-default"
    ) -> EmbeddingsResponse:
        """POST /v1/embeddings."""
        r = self._send("POST", "/v1/embeddings", json={"model": model, "input": inputs})
        return EmbeddingsResponse.model_validate(r.json())

    def models(self) -> list[dict[str, Any]]:
        """GET /v1/models: the aliases your team may use."""
        data: list[dict[str, Any]] = self._send("GET", "/v1/models").json()["data"]
        return data

    def usage(self, days: int = 7) -> dict[str, Any]:
        """GET /v1/usage for your team."""
        data: dict[str, Any] = self._send("GET", "/v1/usage", params={"days": days}).json()
        return data

    def feedback(
        self,
        request_id: str,
        score: int,
        comment: str | None = None,
        label: str | None = None,
    ) -> FeedbackResponse:
        """POST /v1/feedback: rate a response (1 bad .. 5 good)."""
        body = {"request_id": request_id, "score": score, "comment": comment, "label": label}
        r = self._send(
            "POST", "/v1/feedback", json={k: v for k, v in body.items() if v is not None}
        )
        return FeedbackResponse.model_validate(r.json())


def _json(r: httpx.Response) -> Any:
    try:
        return r.json()
    except ValueError:
        return {"title": r.text[:200]}


__all__ = ["GatewayClient", "GatewayError"]
