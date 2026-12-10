import json
import logging

from gateway.obs.logging import JsonFormatter, scrub
from tests.conftest import TEST_KEYS, Gateway, make_settings

# Synthetic values only.
EMAIL = "sam.lee@example.com"
CARD = "4111 1111 1111 1111"


def test_scrub_removes_keys_tokens_and_pii() -> None:
    key = TEST_KEYS["support-app"]
    text = f"key={key} auth=Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0In0.c2lnbmF0dXJlMTIz mail {EMAIL} card {CARD}"
    out = scrub(text)
    assert key not in out and EMAIL not in out and CARD not in out and "eyJ" not in out
    assert "[REDACTED_SECRET]" in out and "[REDACTED_EMAIL]" in out


def test_json_formatter_scrubs_extra_fields() -> None:
    record = logging.makeLogRecord(
        {"name": "t", "levelname": "INFO", "msg": f"user {EMAIL}", "detail": {"note": CARD}}
    )
    line = JsonFormatter().format(record)
    entry = json.loads(line)
    assert entry["request_id"] and "trace_id" in entry
    assert EMAIL not in line and CARD not in line


async def test_metrics_endpoint_exposes_gateway_metrics(gw: Gateway) -> None:
    await gw.client.post(
        "/v1/chat",
        headers=gw.auth("support-app"),
        json={"messages": [{"role": "user", "content": "hello there"}]},
    )
    r = await gw.client.get("/metrics")
    assert r.status_code == 200
    assert "gateway_requests_total" in r.text and "gateway_cost_usd_total" in r.text


async def test_metrics_token_required_when_configured(tmp_path) -> None:  # type: ignore[no-untyped-def]
    import httpx

    from gateway.main import create_app

    app = create_app(make_settings(tmp_path, metrics_token="metrics-token-for-tests-0001"))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        assert (await client.get("/metrics")).status_code == 401
        ok = await client.get(
            "/metrics", headers={"Authorization": "Bearer metrics-token-for-tests-0001"}
        )
        assert ok.status_code == 200


async def test_access_log_has_no_bodies(gw: Gateway, caplog) -> None:  # type: ignore[no-untyped-def]
    caplog.set_level(logging.INFO, logger="gateway.access")
    await gw.client.post(
        "/v1/chat",
        headers=gw.auth("support-app"),
        json={"messages": [{"role": "user", "content": f"my email is {EMAIL}"}]},
    )
    records = [r for r in caplog.records if r.name == "gateway.access"]
    assert records and records[-1].http["path"] == "/v1/chat"  # type: ignore[attr-defined]
    assert all(EMAIL not in r.getMessage() and EMAIL not in str(r.__dict__) for r in caplog.records)
