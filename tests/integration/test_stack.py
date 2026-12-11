"""End-to-end tests against the running docker stack (gateway + Postgres + Redis).

Run with `make up` then `make test-integration`. The gateway URL comes from GATEWAY_URL
(default http://127.0.0.1:8000) and API keys from .env (GATEWAY_BOOTSTRAP_KEYS).
Every call goes to the fake provider; nothing here costs money.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator

import httpx
import pytest
from llm_gateway_client import GatewayClient

from evalkit.target import http_keys

pytestmark = pytest.mark.integration

URL = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8000")
KEYS = http_keys()


def _client(team: str) -> GatewayClient:
    if team not in KEYS:
        pytest.skip(f"no key for {team} in .env")
    return GatewayClient(URL, KEYS[team], timeout=30)


@pytest.fixture(scope="module", autouse=True)
def _stack_up() -> None:
    try:
        r = httpx.get(f"{URL}/readyz", timeout=5)
    except httpx.HTTPError:
        pytest.skip(f"gateway not reachable at {URL}; run `make up`")
    body = r.json()
    assert r.status_code == 200, body
    assert body["database"] and body["redis"]


@pytest.fixture
def support() -> Iterator[GatewayClient]:
    c = _client("support-app")
    yield c
    c.close()


def test_chat_with_prompt_is_logged_to_postgres(support: GatewayClient) -> None:
    before = support.usage(days=1)["total_requests"]
    reply = support.chat(
        prompt="support-triage",
        variables={"ticket": "I was charged twice for my plan this month."},
    )
    assert reply.output.content
    assert reply.prompt is not None and reply.prompt.name == "support-triage"
    after = support.usage(days=1)
    assert after["total_requests"] >= before + 1
    assert after["quota_today"]["tokens_used"] > 0


def test_streaming_ends_with_done(support: GatewayClient) -> None:
    events = list(support.chat_stream([{"role": "user", "content": "Say hello in five words."}]))
    assert events[-1].event == "done"
    assert any(e.event == "delta" for e in events)


def test_cache_hit_on_second_identical_request(support: GatewayClient) -> None:
    text = f"cache probe {uuid.uuid4().hex}"
    first = support.chat([{"role": "user", "content": text}], cache=True)
    second = support.chat([{"role": "user", "content": text}], cache=True)
    assert first.cache.status == "miss"
    assert second.cache.status == "hit"
    assert second.output.content == first.output.content


def test_idempotency_replays_same_response(support: GatewayClient) -> None:
    key = f"it-{uuid.uuid4().hex}"
    msgs = [{"role": "user", "content": f"idempotency probe {key}"}]
    a = support.chat(msgs, idempotency_key=key)
    b = support.chat(msgs, idempotency_key=key)
    assert a.request_id == b.request_id


def test_embeddings(support: GatewayClient) -> None:
    out = support.embeddings(["refund policy", "password reset"])
    assert len(out.data) == 2


def test_rate_limit_returns_429_with_retry_after() -> None:
    if "ratelimit-demo" not in KEYS:
        pytest.skip("no ratelimit-demo key")
    token = httpx.post(
        f"{URL}/v1/auth/token",
        json={"client_id": KEYS["ratelimit-demo"][:12], "client_secret": KEYS["ratelimit-demo"]},
        timeout=10,
    ).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    statuses = []
    with httpx.Client(timeout=30) as http:
        for _ in range(90):
            r = http.post(
                f"{URL}/v1/chat",
                headers=headers,
                json={"messages": [{"role": "user", "content": "hi"}], "max_tokens": 16},
            )
            statuses.append(r.status_code)
            if r.status_code == 429:
                assert int(r.headers["retry-after"]) >= 1
                assert r.headers["content-type"].startswith("application/problem+json")
                break
    assert 429 in statuses


def test_feedback_creates_candidate(support: GatewayClient) -> None:
    reply = support.chat([{"role": "user", "content": "How do I update my billing address?"}])
    support.feedback(reply.request_id, "down", "Too vague.")
    if "platform-admin" not in KEYS:
        pytest.skip("no admin key")
    r = httpx.get(
        f"{URL}/v1/admin/candidates",
        headers={"Authorization": f"Bearer {KEYS['platform-admin']}"},
        timeout=10,
    )
    assert r.status_code == 200
    assert any(c["request_id"] == reply.request_id for c in r.json())


def test_metrics_exposed() -> None:
    r = httpx.get(f"{URL}/metrics", timeout=5)
    if r.status_code == 401:
        pytest.skip("metrics token configured")
    assert "gateway_requests_total" in r.text
