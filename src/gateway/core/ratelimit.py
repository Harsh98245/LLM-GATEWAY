"""Per-team requests-per-minute limit: a token bucket stored in Redis and updated atomically."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

# Atomic refill-and-take. Bucket capacity = rpm, refill = rpm per 60 s.
BUCKET_LUA = """
local key = KEYS[1]
local capacity = tonumber(ARGV[1])
local refill_per_ms = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local cost = tonumber(ARGV[4])
local data = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(data[1])
local ts = tonumber(data[2])
if tokens == nil then
  tokens = capacity
  ts = now
end
local elapsed = math.max(0, now - ts)
tokens = math.min(capacity, tokens + elapsed * refill_per_ms)
local allowed = 0
local retry_ms = 0
if tokens >= cost then
  tokens = tokens - cost
  allowed = 1
else
  retry_ms = math.ceil((cost - tokens) / refill_per_ms)
end
redis.call('HSET', key, 'tokens', tostring(tokens), 'ts', tostring(now))
redis.call('PEXPIRE', key, math.ceil(capacity / refill_per_ms) + 1000)
return {allowed, tostring(tokens), retry_ms}
"""


@dataclass(frozen=True)
class RateDecision:
    """Outcome of one rate-limit check."""

    allowed: bool
    limit: int
    remaining: int
    retry_after_s: int


class RateLimiter:
    """Token bucket per team. Clock is injectable for tests."""

    def __init__(self, redis: Any, clock: Callable[[], float] = time.time) -> None:
        self.redis = redis
        self.clock = clock
        self._script = redis.register_script(BUCKET_LUA)

    async def check(self, team_id: str, rpm: int, cost: int = 1) -> RateDecision:
        """Take ``cost`` tokens from the team's bucket if available."""
        refill_per_ms = rpm / 60_000
        now_ms = int(self.clock() * 1000)
        allowed, tokens, retry_ms = await self._script(
            keys=[f"rl:{team_id}"], args=[rpm, refill_per_ms, now_ms, cost]
        )
        return RateDecision(
            allowed=bool(int(allowed)),
            limit=rpm,
            remaining=max(0, math.floor(float(tokens))),
            retry_after_s=max(1, math.ceil(int(retry_ms) / 1000)) if not int(allowed) else 0,
        )
