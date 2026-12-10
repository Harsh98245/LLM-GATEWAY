"""Shared fixtures: an in-process gateway on SQLite + fakeredis with known (fake) test keys."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from gateway.config import Settings
from gateway.main import create_app
from gateway.state import AppState

ROOT = Path(__file__).resolve().parents[1]

# Obviously fake keys for tests only; they match the lgw_ format.
TEST_KEYS = {
    "platform-admin": "lgw_00000001_testkey-admin-aaaaaaaaaaaaaaaa",
    "support-app": "lgw_00000002_testkey-support-aaaaaaaaaaaaaa",
    "public-demo": "lgw_00000003_testkey-demo-aaaaaaaaaaaaaaaaa",
    "ratelimit-demo": "lgw_00000004_testkey-ratelimit-aaaaaaaaaaa",
    "redteam-noguard": "lgw_00000005_testkey-redteam-aaaaaaaaaaaaa",
    "loadtest": "lgw_00000006_testkey-loadtest-aaaaaaaaaaaa",
}


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    """Settings for an isolated test gateway."""
    values: dict[str, Any] = {
        "env": "test",
        "database_url": f"sqlite+aiosqlite:///{(tmp_path / 'test.db').as_posix()}",
        "redis_url": "fakeredis://",
        "jwt_secret": "test-only-jwt-secret-0123456789abcdef0123",
        "bootstrap_keys": ";".join(f"{t}={k}" for t, k in TEST_KEYS.items()),
        "config_dir": ROOT / "configs",
        "prompts_dir": ROOT / "prompts",
        "auto_setup": True,
        "fake_latency_ms": 0,
        "fake_error_rate": 0.0,
        "trace_sample_rate": 1.0,
        "log_json": False,
        "enable_fault_injection": True,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


@dataclass
class Gateway:
    """A running in-process gateway and an HTTP client bound to it."""

    app: FastAPI
    client: httpx.AsyncClient

    @property
    def state(self) -> AppState:
        state: AppState = self.app.state.gw
        return state

    @staticmethod
    def auth(team: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {TEST_KEYS[team]}"}


@pytest.fixture
async def gw(tmp_path: Path) -> AsyncIterator[Gateway]:
    """A fresh gateway per test."""
    app = create_app(make_settings(tmp_path))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield Gateway(app, client)
