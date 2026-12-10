"""SDK unit tests against httpx.MockTransport (no gateway needed)."""

import json
import random
from typing import Any

import httpx
import pytest
from llm_gateway_client import (
    AsyncGatewayClient,
    AuthenticationError,
    GatewayClient,
    InvalidRequestError,
    RateLimitError,
    RetryConfig,
    UpstreamError,
)
from llm_gateway_client._core import SSEParser

KEY = "lgw_0000abcd_fake-test-key-not-a-secret-000"
NO_WAIT = RetryConfig(max_retries=3, base_delay_s=0.0, max_delay_s=0.0, rng=random.Random(0))

CHAT_OK = {
    "id": "req_1",
    "request_id": "req_1",
    "model": "chat-default",
    "provider": "fake-primary",
    "provider_model": "fake-large",
    "output": {"role": "assistant", "content": "hello"},
    "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
    "cost": {"estimated_usd": 0.0001, "pricing_verified": False},
    "brand_new_field": True,
}


def problem(status: int, slug: str, **extra: Any) -> dict[str, Any]:
    return {"type": f"urn:llm-gateway:problem:{slug}", "title": slug, "status": status, **extra}


class Recorder:
    """A scripted server: each call pops the next (status, body, headers)."""

    def __init__(self, script: list[tuple[int, Any, dict[str, str]]]) -> None:
        self.script = script
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/v1/auth/token":
            return httpx.Response(
                200,
                json={
                    "access_token": f"jwt-{len(self.requests)}",
                    "expires_in": 900,
                    "scope": "chat",
                },
            )
        status, body, headers = self.script.pop(0)
        if isinstance(body, str):
            return httpx.Response(status, text=body, headers=headers)
        return httpx.Response(status, json=body, headers=headers)

    def api_calls(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path != "/v1/auth/token"]


def client(rec: Recorder, **kw: Any) -> GatewayClient:
    return GatewayClient("http://gw", KEY, transport=httpx.MockTransport(rec), retry=NO_WAIT, **kw)


def test_chat_parses_response_and_keeps_unknown_fields() -> None:
    rec = Recorder([(200, CHAT_OK, {})])
    resp = client(rec).chat([{"role": "user", "content": "hi"}], max_tokens=10)
    assert resp.text == "hello" and resp.usage.total_tokens == 4
    assert resp.model_extra == {"brand_new_field": True}
    sent = json.loads(rec.api_calls()[0].content)
    assert sent == {
        "stream": False,
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 10,
    }


def test_token_exchange_and_bearer_header() -> None:
    rec = Recorder([(200, CHAT_OK, {}), (200, CHAT_OK, {})])
    c = client(rec)
    c.chat(prompt="support-triage", variables={"ticket": "x"})
    c.chat(prompt="support-triage", variables={"ticket": "y"})
    token_calls = [r for r in rec.requests if r.url.path == "/v1/auth/token"]
    assert len(token_calls) == 1  # cached
    assert json.loads(token_calls[0].content)["client_id"] == KEY[:12]
    assert rec.api_calls()[0].headers["authorization"] == "Bearer jwt-1"


def test_api_key_mode_sends_key() -> None:
    rec = Recorder([(200, CHAT_OK, {})])
    client(rec, auth="api_key").chat([{"role": "user", "content": "hi"}])
    assert rec.requests[0].headers["authorization"] == f"Bearer {KEY}"


def test_401_refreshes_token_once() -> None:
    rec = Recorder([(401, problem(401, "unauthorized"), {}), (200, CHAT_OK, {})])
    client(rec).chat([{"role": "user", "content": "hi"}])
    assert len([r for r in rec.requests if r.url.path == "/v1/auth/token"]) == 2
    rec2 = Recorder(
        [(401, problem(401, "unauthorized"), {}), (401, problem(401, "unauthorized"), {})]
    )
    with pytest.raises(AuthenticationError):
        client(rec2).chat([{"role": "user", "content": "hi"}])


def test_retries_503_then_succeeds_with_same_idempotency_key() -> None:
    rec = Recorder(
        [(503, problem(503, "upstream-unavailable"), {"Retry-After": "0"}), (200, CHAT_OK, {})]
    )
    client(rec).chat([{"role": "user", "content": "hi"}])
    calls = rec.api_calls()
    assert len(calls) == 2
    assert calls[0].headers["idempotency-key"] == calls[1].headers["idempotency-key"]


def test_gives_up_after_max_retries() -> None:
    rec = Recorder([(502, problem(502, "upstream-error"), {})] * 4)
    with pytest.raises(UpstreamError):
        client(rec).chat([{"role": "user", "content": "hi"}])
    assert len(rec.api_calls()) == 4


def test_spend_cap_is_not_retried() -> None:
    rec = Recorder(
        [(429, problem(429, "spend-cap-reached", detail="cap"), {"Retry-After": "3600"})]
    )
    with pytest.raises(RateLimitError) as exc:
        client(rec).chat([{"role": "user", "content": "hi"}])
    assert exc.value.slug == "spend-cap-reached" and exc.value.retry_after == 3600
    assert len(rec.api_calls()) == 1


def test_long_retry_after_is_not_waited_for() -> None:
    rec = Recorder([(429, problem(429, "rate-limited"), {"Retry-After": "120"})])
    with pytest.raises(RateLimitError):
        client(rec).chat([{"role": "user", "content": "hi"}])


def test_guardrail_block_is_typed_and_not_retried() -> None:
    body = problem(400, "input-blocked", request_id="req_9", guardrails=[{"check": "injection"}])
    rec = Recorder([(400, body, {})])
    with pytest.raises(InvalidRequestError) as exc:
        client(rec).chat([{"role": "user", "content": "x"}])
    assert exc.value.slug == "input-blocked" and exc.value.request_id == "req_9"
    assert exc.value.body["guardrails"][0]["check"] == "injection"


def test_non_json_error_body() -> None:
    rec = Recorder([(500, "Internal Server Error", {})])
    with pytest.raises(Exception) as exc:
        client(rec).chat([{"role": "user", "content": "x"}])
    assert "500" in str(exc.value)


def test_connection_error_retried() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/auth/token":
            return httpx.Response(
                200, json={"access_token": "t", "expires_in": 900, "scope": "chat"}
            )
        calls["n"] += 1
        if calls["n"] < 3:
            raise httpx.ConnectError("refused")
        return httpx.Response(200, json=CHAT_OK)

    c = GatewayClient("http://gw", KEY, transport=httpx.MockTransport(handler), retry=NO_WAIT)
    assert c.chat([{"role": "user", "content": "x"}]).text == "hello"


def test_sse_parser() -> None:
    p = SSEParser()
    lines = ["event: delta", 'data: {"text":"hi"}', "", "event: done", "data: {}", ""]
    events = [e for e in (p.feed_line(line) for line in lines) if e]
    assert [e.event for e in events] == ["delta", "done"] and events[0].text == "hi"


def test_stream_yields_events() -> None:
    sse = 'event: meta\ndata: {"id":"r"}\n\nevent: delta\ndata: {"text":"a "}\n\nevent: delta\ndata: {"text":"b"}\n\nevent: done\ndata: {}\n\n'
    rec = Recorder([(200, sse, {"content-type": "text/event-stream"})])
    events = list(client(rec).chat_stream([{"role": "user", "content": "x"}]))
    assert "".join(e.text for e in events) == "a b" and events[-1].event == "done"


def test_retry_config_backoff_bounds() -> None:
    cfg = RetryConfig(base_delay_s=1, max_delay_s=4, rng=random.Random(1))
    assert all(0 <= cfg.delay(a, None) <= min(4, 2 ** (a - 1)) for a in range(1, 8))  # type: ignore[operator]
    assert cfg.delay(1, 2.5) == 2.5 and cfg.delay(1, 31) is None


async def test_async_client_retries_and_parses() -> None:
    rec = Recorder([(429, problem(429, "rate-limited"), {"Retry-After": "0"}), (200, CHAT_OK, {})])
    async with AsyncGatewayClient(
        "http://gw", KEY, transport=httpx.MockTransport(rec), retry=NO_WAIT
    ) as c:
        resp = await c.chat([{"role": "user", "content": "hi"}])
    assert resp.text == "hello" and len(rec.api_calls()) == 2
