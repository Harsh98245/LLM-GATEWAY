from datetime import UTC, datetime

import fakeredis
import pytest

from gateway.api.errors import ProblemError
from gateway.core.authn import TeamInfo
from gateway.core.quota import QuotaManager, seconds_until_utc_midnight
from gateway.core.ratelimit import RateLimiter
from tests.conftest import Gateway

MSG = {"messages": [{"role": "user", "content": "hello"}], "max_tokens": 16}


class Clock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def team(**kw: object) -> TeamInfo:
    base = dict(
        id="t1",
        name="t1",
        scopes=frozenset({"chat"}),
        rpm=60,
        tokens_per_day=1000,
        spend_per_day_usd=1.0,
        allowed_aliases=frozenset({"*"}),
        allow_live=False,
        guardrail_policy="default",
        active=True,
    )
    base.update(kw)
    return TeamInfo(**base)  # type: ignore[arg-type]


async def test_token_bucket_burst_then_refill() -> None:
    clock = Clock()
    limiter = RateLimiter(fakeredis.FakeAsyncRedis(decode_responses=True), clock=clock)
    results = [await limiter.check("t", rpm=3) for _ in range(4)]
    assert [r.allowed for r in results] == [True, True, True, False]
    assert results[-1].retry_after_s == 20  # 3 per minute -> one token every 20 s
    clock.t += 20
    assert (await limiter.check("t", rpm=3)).allowed


async def test_buckets_are_per_team() -> None:
    limiter = RateLimiter(fakeredis.FakeAsyncRedis(decode_responses=True), clock=Clock())
    assert (await limiter.check("a", rpm=1)).allowed
    assert not (await limiter.check("a", rpm=1)).allowed
    assert (await limiter.check("b", rpm=1)).allowed


async def test_quota_reserve_settle_release() -> None:
    q = QuotaManager(fakeredis.FakeAsyncRedis(decode_responses=True), clock=Clock())
    t = team(tokens_per_day=100, spend_per_day_usd=1.0)
    res = await q.reserve(t, 80, 0.5)
    await q.settle(res, 30, 0.1)
    status = await q.status(t)
    assert status.tokens_used == 30 and status.spend_used_usd == pytest.approx(0.1)
    res2 = await q.reserve(t, 70, 0.5)
    await q.release(res2)
    assert (await q.status(t)).tokens_used == 30


async def test_spend_cap_is_hard_stop() -> None:
    q = QuotaManager(fakeredis.FakeAsyncRedis(decode_responses=True), clock=Clock())
    t = team(tokens_per_day=10**9, spend_per_day_usd=0.01)
    await q.reserve(t, 10, 0.006)
    with pytest.raises(ProblemError) as exc:
        await q.reserve(t, 10, 0.006)
    assert exc.value.status == 429 and exc.value.slug == "spend-cap-reached"
    assert int(exc.value.headers["Retry-After"]) > 0


async def test_token_quota() -> None:
    q = QuotaManager(fakeredis.FakeAsyncRedis(decode_responses=True), clock=Clock())
    with pytest.raises(ProblemError) as exc:
        await q.reserve(team(tokens_per_day=50), 51, 0.0)
    assert exc.value.slug == "token-quota-exceeded"


async def test_quota_resets_next_utc_day() -> None:
    clock = Clock(datetime(2026, 1, 1, 23, 59, tzinfo=UTC).timestamp())
    q = QuotaManager(fakeredis.FakeAsyncRedis(decode_responses=True), clock=clock)
    t = team(tokens_per_day=10)
    await q.reserve(t, 10, 0.0)
    with pytest.raises(ProblemError):
        await q.reserve(t, 1, 0.0)
    clock.t += 120
    await q.reserve(t, 10, 0.0)


def test_seconds_until_midnight() -> None:
    assert seconds_until_utc_midnight(datetime(2026, 1, 1, 23, 59, 0, tzinfo=UTC)) == 60


async def test_api_returns_429_with_retry_after(gw: Gateway) -> None:
    admin = gw.auth("platform-admin")
    teams = (await gw.client.get("/v1/admin/teams", headers=admin)).json()
    tid = next(t["id"] for t in teams if t["name"] == "ratelimit-demo")
    await gw.client.patch(f"/v1/admin/teams/{tid}", headers=admin, json={"rpm": 2})
    codes = [
        (await gw.client.post("/v1/chat", headers=gw.auth("ratelimit-demo"), json=MSG)).status_code
        for _ in range(3)
    ]
    assert codes == [200, 200, 429]
    r = await gw.client.post("/v1/chat", headers=gw.auth("ratelimit-demo"), json=MSG)
    assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1
    assert r.json()["type"].endswith("rate-limited")


async def test_api_spend_cap_hard_stop(gw: Gateway) -> None:
    admin = gw.auth("platform-admin")
    teams = (await gw.client.get("/v1/admin/teams", headers=admin)).json()
    tid = next(t["id"] for t in teams if t["name"] == "support-app")
    # one worst-case reservation at fake-large prices: 16 output tokens * $10/Mtok ~ $0.00016+
    await gw.client.patch(
        f"/v1/admin/teams/{tid}", headers=admin, json={"spend_per_day_usd": 0.0003}
    )
    first = await gw.client.post("/v1/chat", headers=gw.auth("support-app"), json=MSG)
    assert first.status_code == 200
    statuses = [
        (await gw.client.post("/v1/chat", headers=gw.auth("support-app"), json=MSG)).status_code
        for _ in range(5)
    ]
    assert 429 in statuses
    usage = (await gw.client.get("/v1/usage", headers=gw.auth("support-app"))).json()
    assert usage["quota_today"]["spend_used_usd"] <= 0.0003


async def test_rate_limit_headers_present(gw: Gateway) -> None:
    r = await gw.client.post("/v1/chat", headers=gw.auth("support-app"), json=MSG)
    assert r.headers["x-ratelimit-limit"] == "300"
    assert int(r.headers["x-ratelimit-remaining"]) < 300


async def test_redis_down_fails_closed(gw: Gateway) -> None:
    async def broken(*a: object, **k: object) -> None:
        raise ConnectionError("redis down")

    gw.state.limiter.check = broken  # type: ignore[method-assign]
    r = await gw.client.post("/v1/chat", headers=gw.auth("support-app"), json=MSG)
    assert r.status_code == 503 and r.json()["type"].endswith("limits-unavailable")
