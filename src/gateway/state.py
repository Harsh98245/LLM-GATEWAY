"""AppState: every long-lived service the request handlers need, built once at startup."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from gateway.config import AppConfig, Settings
from gateway.core.authn import Authenticator
from gateway.core.cache import ResponseCache
from gateway.core.idempotency import IdempotencyStore
from gateway.core.quota import QuotaManager
from gateway.core.ratelimit import RateLimiter
from gateway.core.router import Router
from gateway.core.traces import TraceStore
from gateway.core.usage import UsageWriter
from gateway.db.session import Database
from gateway.guardrails.pipeline import GuardrailPipeline
from gateway.prompts.registry import PromptRegistry


@dataclass
class AppState:
    """Container for shared services (attached to ``app.state.gw``)."""

    settings: Settings
    config: AppConfig
    db: Database
    redis: Any
    auth: Authenticator
    router: Router
    usage: UsageWriter
    limiter: RateLimiter
    quotas: QuotaManager
    prompts: PromptRegistry
    guardrails: GuardrailPipeline
    cache: ResponseCache
    idempotency: IdempotencyStore
    traces: TraceStore
