"""FastAPI application factory."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from gateway.config import Settings, get_settings, load_app_config


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the gateway FastAPI app with all routes and middleware."""
    settings = settings or get_settings()
    app_config = load_app_config(settings.config_dir)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.settings = settings
        app.state.app_config = app_config
        yield

    app = FastAPI(title="LLM Gateway", version="0.1.0", lifespan=lifespan)

    @app.get("/healthz", tags=["ops"])
    async def healthz() -> dict[str, str]:
        """Liveness probe."""
        return {"status": "ok"}

    return app
