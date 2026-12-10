import random
from pathlib import Path

import pytest

from gateway.config import ProviderConfig, load_app_config
from gateway.core.circuit_breaker import BreakerBoard, CircuitBreaker
from gateway.core.retries import RetriesExhaustedError, RetryPolicy, call_with_retries
from gateway.core.router import AliasNotFoundError, NoTargetsAvailableError, Router
from gateway.providers.base import Provider, ProviderError, ProviderRequest
from gateway.providers.fake import FakeProvider
from tests.conftest import Gateway

ROOT = Path(__file__).resolve().parents[2]
FAST_RETRY = RetryPolicy(max_attempts=3, base_delay_s=0.0, max_delay_s=0.0)


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def _fake(name: str) -> FakeProvider:
    return FakeProvider(
        name, ProviderConfig(type="fake"), latency_override_ms=0, error_rate_override=0
    )


def _router(**overrides: Provider) -> tuple[Router, dict[str, Provider]]:
    cfg = load_app_config(ROOT / "configs").models
    providers: dict[str, Provider] = {
        "fake-primary": _fake("fake-primary"),
        "fake-secondary": _fake("fake-secondary"),
    }
    providers.update(overrides)
    return Router(
        cfg, providers, BreakerBoard(failure_threshold=3, recovery_s=5), FAST_RETRY
    ), providers


REQ = ProviderRequest(model="", messages=[{"role": "user", "content": "hello there"}])


def test_breaker_state_machine() -> None:
    clock = Clock()
    b = CircuitBreaker("p", failure_threshold=2, recovery_s=10, clock=clock)
    assert b.allow()
    b.record_failure()
    assert b.state == "closed"
    b.record_failure()
    assert b.state == "open" and not b.allow()
    clock.t = 10.0
    assert b.state == "half_open"
    assert b.allow() and not b.allow(), "only one trial call in half-open"
    b.record_failure()
    assert b.state == "open"
    clock.t = 25.0
    assert b.allow()
    b.record_success()
    assert b.state == "closed"


def test_backoff_has_full_jitter_and_cap() -> None:
    policy = RetryPolicy(base_delay_s=0.1, max_delay_s=1.0)
    rng = random.Random(0)
    delays = [policy.backoff(a, rng) for a in range(1, 10)]
    assert all(0 <= d <= 1.0 for d in delays)
    assert len(set(delays)) == len(delays)


async def test_retries_until_success() -> None:
    calls = {"n": 0}

    async def flaky() -> str:
        calls["n"] += 1
        if calls["n"] < 3:
            raise ProviderError("server_error", "x", retryable=True)
        return "ok"

    result, attempts = await call_with_retries(flaky, FAST_RETRY, should_retry=lambda e: True)
    assert (result, attempts) == ("ok", 3)


async def test_no_retry_on_non_retryable() -> None:
    async def bad() -> str:
        raise ProviderError("invalid_request", "x", retryable=False)

    with pytest.raises(RetriesExhaustedError) as exc:
        await call_with_retries(
            bad, FAST_RETRY, should_retry=lambda e: isinstance(e, ProviderError) and e.retryable
        )
    assert exc.value.attempts == 1


async def test_long_retry_after_skips_waiting() -> None:
    async def limited() -> str:
        raise ProviderError("rate_limit", "x", retryable=True, retry_after=60)

    with pytest.raises(RetriesExhaustedError) as exc:
        await call_with_retries(
            limited,
            RetryPolicy(max_delay_s=1.0),
            should_retry=lambda e: True,
            retry_after=lambda e: e.retry_after if isinstance(e, ProviderError) else None,
        )
    assert exc.value.attempts == 1


async def test_primary_serves_when_healthy() -> None:
    router, _ = _router()
    resp, info = await router.chat("chat-default", REQ)
    assert info.provider == "fake-primary" and not info.fallback_used and resp.model == "fake-large"


async def test_fallback_when_primary_down() -> None:
    router, providers = _router()
    primary = providers["fake-primary"]
    assert isinstance(primary, FakeProvider)
    primary.set_faults(down=True)
    _, info = await router.chat("chat-default", REQ)
    assert info.provider == "fake-secondary" and info.fallback_used and info.attempts == 1


async def test_breaker_opens_then_skips_primary() -> None:
    router, providers = _router()
    primary = providers["fake-primary"]
    assert isinstance(primary, FakeProvider)
    primary.set_faults(down=True)
    await router.chat("chat-default", REQ)  # 3 failed attempts -> breaker opens
    assert router.breakers.get("fake-primary").state == "open"
    seen_before = len(primary.seen)
    _, info = await router.chat("chat-default", REQ)
    assert len(primary.seen) == seen_before, "open breaker must not call the provider"
    assert "fake-primary" in info.skipped


async def test_all_targets_down() -> None:
    router, providers = _router()
    for p in providers.values():
        assert isinstance(p, FakeProvider)
        p.set_faults(down=True)
    with pytest.raises(NoTargetsAvailableError) as exc:
        await router.chat("chat-default", REQ)
    assert not exc.value.all_open
    with pytest.raises(NoTargetsAvailableError) as exc2:
        await router.chat("chat-default", REQ)
    assert exc2.value.all_open


async def test_invalid_request_does_not_fall_back() -> None:
    class Rejecting(FakeProvider):
        async def chat(self, req: ProviderRequest):  # type: ignore[no-untyped-def]
            raise ProviderError("invalid_request", "bad", retryable=False)

    router, providers = _router(
        **{"fake-primary": Rejecting("fake-primary", ProviderConfig(type="fake"))}
    )
    with pytest.raises(ProviderError):
        await router.chat("chat-default", REQ)
    secondary = providers["fake-secondary"]
    assert isinstance(secondary, FakeProvider) and len(secondary.seen) == 0


async def test_timeout_counts_as_failure() -> None:
    slow = FakeProvider(
        "fake-primary", ProviderConfig(type="fake", timeout_s=0.01), latency_override_ms=200
    )
    router, _ = _router(**{"fake-primary": slow})
    _, info = await router.chat("chat-default", REQ)
    assert info.provider == "fake-secondary"


async def test_unknown_or_wrong_kind_alias() -> None:
    router, _ = _router()
    with pytest.raises(AliasNotFoundError):
        await router.chat("nope", REQ)
    with pytest.raises(AliasNotFoundError):
        await router.chat("embed-default", REQ)


async def test_embed_and_stream_route() -> None:
    router, _ = _router()
    emb, _ = await router.embed("embed-default", ["a b c", "d e f"])
    assert len(emb.vectors) == 2
    stream, info = await router.stream("chat-default", REQ)
    events = [e async for e in stream]
    assert info.provider == "fake-primary" and len(events) >= 2


async def test_live_alias_unconfigured_is_unavailable() -> None:
    router, _ = _router()
    with pytest.raises(NoTargetsAvailableError):
        await router.chat("claude", REQ)


async def test_admin_fault_injection_endpoint(gw: Gateway) -> None:
    admin = gw.auth("platform-admin")
    r = await gw.client.post(
        "/v1/admin/providers/fake-primary/faults", headers=admin, json={"down": True}
    )
    assert r.status_code == 200 and r.json()["down"] is True
    listed = await gw.client.get("/v1/admin/providers", headers=admin)
    assert {p["name"] for p in listed.json()} >= {"fake-primary", "fake-secondary"}
    denied = await gw.client.post(
        "/v1/admin/providers/fake-primary/faults",
        headers=gw.auth("support-app"),
        json={"down": False},
    )
    assert denied.status_code == 403
