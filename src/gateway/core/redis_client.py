"""Redis client factory. ``fakeredis://`` gives an in-process Redis for tests and offline evals."""

from __future__ import annotations

from typing import Any

import redis.asyncio as aioredis


def create_redis(url: str) -> Any:
    """Return an async Redis client (real, or fakeredis when url starts with fakeredis://)."""
    if url.startswith("fakeredis://"):
        import fakeredis

        return fakeredis.FakeAsyncRedis(decode_responses=True)
    return aioredis.from_url(url, decode_responses=True, health_check_interval=30)
