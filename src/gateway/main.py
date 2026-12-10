"""FastAPI application factory."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from gateway.api import admin, admin_prompts, auth, chat, embeddings, models, usage
from gateway.api.errors import install_error_handlers
from gateway.api.middleware import BodySizeLimitMiddleware, RequestIdMiddleware
from gateway.config import Settings, get_settings, load_app_config
from gateway.core.authn import Authenticator
from gateway.core.cache import ResponseCache
from gateway.core.idempotency import IdempotencyStore
from gateway.core.quota import QuotaManager
from gateway.core.ratelimit import RateLimiter
from gateway.core.redis_client import create_redis
from gateway.core.router import Router
from gateway.core.usage import UsageWriter
from gateway.db.session import Database
from gateway.guardrails.pipeline import GuardrailPipeline, classifier_from_router
from gateway.prompts.registry import PromptRegistry
from gateway.providers.factory import build_providers
from gateway.seed import seed_all
from gateway.state import AppState


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the gateway FastAPI app with all routes and middleware."""
    settings = settings or get_settings()
    app_config = load_app_config(settings.config_dir)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        db = Database(settings.database_url)
        redis = create_redis(settings.redis_url)
        if settings.auto_setup:
            await db.create_all()
            await seed_all(db, settings, app_config)
        router = Router(app_config.models, build_providers(app_config.models, settings))
        usage_writer = UsageWriter(db)
        usage_writer.start()
        app.state.gw = AppState(
            settings=settings,
            config=app_config,
            db=db,
            redis=redis,
            auth=Authenticator(db, settings),
            router=router,
            usage=usage_writer,
            limiter=RateLimiter(redis),
            quotas=QuotaManager(redis),
            prompts=PromptRegistry(db),
            guardrails=GuardrailPipeline(
                app_config.guardrails, classifier=classifier_from_router(router)
            ),
            cache=ResponseCache(redis, settings.cache_ttl_seconds),
            idempotency=IdempotencyStore(redis, settings.idempotency_ttl_seconds),
        )
        try:
            yield
        finally:
            await usage_writer.aclose()
            await router.aclose()
            await redis.aclose()
            await db.dispose()

    app = FastAPI(
        title="LLM Gateway",
        version="0.1.0",
        description=(
            "One authenticated, versioned API in front of LLM providers. "
            "Errors use application/problem+json (RFC 9457)."
        ),
        lifespan=lifespan,
    )
    install_error_handlers(app)
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_request_bytes)
    app.add_middleware(RequestIdMiddleware)

    for module in (auth, chat, embeddings, models, usage, admin, admin_prompts):
        app.include_router(module.router)

    @app.get("/healthz", tags=["ops"])
    async def healthz() -> dict[str, str]:
        """Liveness probe: the process is up."""
        return {"status": "ok"}

    @app.get("/readyz", tags=["ops"])
    async def readyz() -> JSONResponse:
        """Readiness probe: database and Redis answer."""
        state: AppState = app.state.gw
        db_ok = await state.db.ping()
        try:
            redis_ok = bool(await state.redis.ping())
        except Exception:
            redis_ok = False
        ok = db_ok and redis_ok
        return JSONResponse(
            {"status": "ok" if ok else "degraded", "database": db_ok, "redis": redis_ok},
            status_code=200 if ok else 503,
        )

    return app


def app_factory() -> FastAPI:
    """Entry point for ``uvicorn gateway.main:app_factory --factory``."""
    return create_app()
