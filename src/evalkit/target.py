"""Where evals send requests: an in-process gateway (default) or a running one over HTTP.

In-process mode starts the real FastAPI app with SQLite in a temp folder, fakeredis and
the fake providers, with provider error injection turned off so runs are repeatable.
Throwaway API keys are generated for that process only. Nothing leaves the machine.

HTTP mode targets ``--base-url`` and reads keys from ``LLM_EVAL_KEY_<TEAM>`` (team name
upper-cased, dashes as underscores) or from ``GATEWAY_BOOTSTRAP_KEYS`` in the environment
or ``.env``.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from llm_gateway_client import AsyncGatewayClient, RetryConfig

from evalkit.definitions import REPO_ROOT

TEAMS = (
    "platform-admin",
    "support-app",
    "public-demo",
    "loadtest",
    "ratelimit-demo",
    "redteam-noguard",
)


@dataclass
class GatewayTarget:
    """Hands out SDK clients per team for one eval run."""

    mode: str
    base_url: str
    keys: dict[str, str]
    transport: Any = None
    live_providers: bool = False
    _clients: dict[str, AsyncGatewayClient] = field(default_factory=dict)

    def client(self, team: str) -> AsyncGatewayClient:
        """A shared client authenticated as ``team``."""
        if team not in self._clients:
            if team not in self.keys:
                raise KeyError(f"no API key for team {team!r} (see evalkit.target docs)")
            self._clients[team] = AsyncGatewayClient(
                self.base_url,
                self.keys[team],
                transport=self.transport,
                timeout=120,
                retry=RetryConfig(max_retries=4, max_retry_after_s=30),
            )
        return self._clients[team]

    async def aclose(self) -> None:
        """Close every client."""
        for c in self._clients.values():
            await c.aclose()


def _read_dotenv(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def http_keys() -> dict[str, str]:
    """API keys for HTTP mode from LLM_EVAL_KEY_* or GATEWAY_BOOTSTRAP_KEYS (env or .env)."""
    keys: dict[str, str] = {}
    env = {**_read_dotenv(REPO_ROOT / ".env"), **os.environ}
    for part in env.get("GATEWAY_BOOTSTRAP_KEYS", "").split(";"):
        if "=" in part:
            team, key = part.split("=", 1)
            keys[team.strip()] = key.strip()
    for team in TEAMS:
        var = "LLM_EVAL_KEY_" + team.upper().replace("-", "_")
        if env.get(var):
            keys[team] = env[var]
    return keys


@asynccontextmanager
async def open_target(
    base_url: str | None = None, *, live: bool = False
) -> AsyncIterator[GatewayTarget]:
    """Yield a GatewayTarget: in-process when ``base_url`` is None, else HTTP.

    ``live=True`` lets the in-process gateway call real providers. It also needs
    ``GATEWAY_ENABLE_LIVE_PROVIDERS=true`` in the environment, so one flag alone never
    spends money.
    """
    if live and os.environ.get("GATEWAY_ENABLE_LIVE_PROVIDERS", "").lower() != "true":
        raise RuntimeError("--live needs GATEWAY_ENABLE_LIVE_PROVIDERS=true in the environment")
    if base_url:
        target = GatewayTarget("http", base_url, http_keys())
        try:
            yield target
        finally:
            await target.aclose()
        return

    from gateway.config import Settings
    from gateway.core.keys import generate_api_key
    from gateway.main import create_app

    keys = {team: generate_api_key()[0] for team in TEAMS}
    with tempfile.TemporaryDirectory(prefix="evalkit-") as tmp:
        settings = Settings(
            env="test",
            database_url=f"sqlite+aiosqlite:///{(Path(tmp) / 'eval.db').as_posix()}",
            redis_url="fakeredis://",
            jwt_secret=os.urandom(24).hex(),
            bootstrap_keys=";".join(f"{t}={k}" for t, k in keys.items()),
            config_dir=REPO_ROOT / "configs",
            prompts_dir=REPO_ROOT / "prompts",
            auto_setup=True,
            fake_error_rate=0.0,
            enable_live_providers=live,
            trace_sample_rate=0.0,
            _env_file=None,
        )
        app = create_app(settings)
        async with app.router.lifespan_context(app):
            target = GatewayTarget(
                "in-process",
                "http://evalkit.local",
                keys,
                httpx.ASGITransport(app=app),
                live_providers=live,
            )
            try:
                yield target
            finally:
                await target.aclose()
