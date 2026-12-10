import json

from tests.conftest import Gateway

MSG = {"messages": [{"role": "user", "content": "Summarize: my card was declined at the store."}]}


def parse_sse(text: str) -> list[tuple[str, dict]]:
    events = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        events.append((lines["event"], json.loads(lines["data"])))
    return events


async def test_chat_returns_usage_cost_model_and_cache(gw: Gateway) -> None:
    r = await gw.client.post("/v1/chat", headers=gw.auth("support-app"), json=MSG)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["request_id"] == r.headers["x-request-id"]
    assert body["provider"] == "fake-primary" and body["provider_model"] == "fake-large"
    assert (
        body["usage"]["total_tokens"]
        == body["usage"]["input_tokens"] + body["usage"]["output_tokens"]
    )
    assert body["cost"]["estimated_usd"] > 0 and body["cost"]["pricing_verified"] is False
    assert body["cache"]["status"] == "bypass"
    assert r.headers["x-model-used"] == "fake-primary/fake-large"


async def test_chat_requires_chat_scope(gw: Gateway) -> None:
    key = gw.auth("support-app")["Authorization"].split()[1]
    token = (
        await gw.client.post(
            "/v1/auth/token", json={"client_id": key[:12], "client_secret": key, "scope": "embed"}
        )
    ).json()["access_token"]
    r = await gw.client.post("/v1/chat", headers={"Authorization": f"Bearer {token}"}, json=MSG)
    assert r.status_code == 403


async def test_model_not_allowed_for_team(gw: Gateway) -> None:
    r = await gw.client.post(
        "/v1/chat", headers=gw.auth("public-demo"), json={**MSG, "model": "judge-default"}
    )
    assert r.status_code == 403 and r.json()["type"].endswith("model-not-allowed")


async def test_unknown_model(gw: Gateway) -> None:
    r = await gw.client.post(
        "/v1/chat", headers=gw.auth("platform-admin"), json={**MSG, "model": "nope"}
    )
    assert r.status_code == 404


async def test_live_model_refused_when_live_disabled(gw: Gateway) -> None:
    r = await gw.client.post(
        "/v1/chat", headers=gw.auth("platform-admin"), json={**MSG, "model": "claude"}
    )
    assert r.status_code == 403 and r.json()["type"].endswith("live-provider-disabled")


async def test_empty_request_rejected(gw: Gateway) -> None:
    r = await gw.client.post("/v1/chat", headers=gw.auth("support-app"), json={})
    assert r.status_code == 422


async def test_unknown_fields_rejected(gw: Gateway) -> None:
    r = await gw.client.post("/v1/chat", headers=gw.auth("support-app"), json={**MSG, "foo": 1})
    assert r.status_code == 422
    assert r.headers["content-type"].startswith("application/problem+json")


async def test_streaming_sse(gw: Gateway) -> None:
    r = await gw.client.post(
        "/v1/chat", headers=gw.auth("support-app"), json={**MSG, "stream": True}
    )
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(r.text)
    assert events[0][0] == "meta" and events[-1][0] == "done"
    text = "".join(d["text"] for e, d in events if e == "delta")
    assert events[-1][1]["output"]["content"] == text
    assert events[-1][1]["usage"]["output_tokens"] > 0


async def test_fallback_visible_in_response(gw: Gateway) -> None:
    admin = gw.auth("platform-admin")
    await gw.client.post(
        "/v1/admin/providers/fake-primary/faults", headers=admin, json={"down": True}
    )
    r = await gw.client.post("/v1/chat", headers=gw.auth("support-app"), json=MSG)
    assert r.status_code == 200
    assert r.json()["fallback_used"] is True and r.json()["provider"] == "fake-secondary"


async def test_all_providers_down_gives_problem(gw: Gateway) -> None:
    admin = gw.auth("platform-admin")
    for name in ("fake-primary", "fake-secondary"):
        await gw.client.post(
            f"/v1/admin/providers/{name}/faults", headers=admin, json={"down": True}
        )
    r = await gw.client.post("/v1/chat", headers=gw.auth("support-app"), json=MSG)
    assert r.status_code == 502 and r.json()["type"].endswith("upstream-error")
    # Breakers open after 5 consecutive failures (3 attempts per request), so within a few
    # requests the gateway stops calling providers and answers 503 with Retry-After.
    statuses = []
    for _ in range(3):
        r2 = await gw.client.post("/v1/chat", headers=gw.auth("support-app"), json=MSG)
        statuses.append(r2.status_code)
    assert statuses[-1] == 503 and "retry-after" in r2.headers
    assert r2.json()["type"].endswith("upstream-unavailable")


async def test_embeddings(gw: Gateway) -> None:
    r = await gw.client.post(
        "/v1/embeddings",
        headers=gw.auth("support-app"),
        json={"input": ["first text", "second text"]},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["data"]) == 2 and len(body["data"][0]["embedding"]) == 256
    assert body["usage"]["output_tokens"] == 0


async def test_embeddings_wrong_kind(gw: Gateway) -> None:
    r = await gw.client.post(
        "/v1/embeddings",
        headers=gw.auth("support-app"),
        json={"model": "chat-default", "input": "x"},
    )
    assert r.status_code == 404


async def test_deprecated_completions_headers(gw: Gateway) -> None:
    r = await gw.client.post(
        "/v1/completions", headers=gw.auth("support-app"), json={"prompt": "hello there"}
    )
    assert r.status_code == 200
    assert r.headers["deprecation"].startswith("@")
    assert "2027" in r.headers["sunset"]
    assert 'rel="successor-version"' in r.headers["link"]
    assert r.json()["object"] == "text_completion"


async def test_deprecated_alias_warns(gw: Gateway) -> None:
    r = await gw.client.post(
        "/v1/chat", headers=gw.auth("support-app"), json={**MSG, "model": "chat-legacy"}
    )
    assert r.status_code == 200
    assert r.headers["deprecation"] == "true" and r.headers["sunset"] == "2027-06-30"
    assert any("deprecated" in w for w in r.json()["warnings"])


async def test_usage_report(gw: Gateway) -> None:
    for _ in range(3):
        await gw.client.post("/v1/chat", headers=gw.auth("support-app"), json=MSG)
    r = await gw.client.get("/v1/usage", headers=gw.auth("support-app"))
    assert r.status_code == 200
    body = r.json()
    assert body["team"] == "support-app" and body["total_requests"] == 3
    assert body["rows"][0]["cost_usd"] > 0
    other = await gw.client.get("/v1/usage?team=support-app", headers=gw.auth("public-demo"))
    assert other.status_code == 403
    admin = await gw.client.get("/v1/usage?team=support-app", headers=gw.auth("platform-admin"))
    assert admin.json()["total_requests"] == 3
