"""Prometheus metrics. Exposed at GET /metrics.

The gateway runs one uvicorn worker per container, so the default (single-process)
registry is accurate. Scale out with more containers rather than more workers.
"""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

from gateway.core.circuit_breaker import STATE_VALUE

LATENCY_BUCKETS = (0.01, 0.025, 0.05, 0.1, 0.2, 0.3, 0.5, 0.75, 1, 1.5, 2.5, 5, 10, 30)

REQUESTS = Counter("gateway_requests_total", "API requests", ["route", "status", "team"])
REQUEST_LATENCY = Histogram(
    "gateway_request_duration_seconds",
    "End-to-end request latency",
    ["route", "model_alias", "team"],
    buckets=LATENCY_BUCKETS,
)
PROVIDER_LATENCY = Histogram(
    "gateway_provider_duration_seconds",
    "Latency of individual provider calls",
    ["provider", "model"],
    buckets=LATENCY_BUCKETS,
)
PROVIDER_ERRORS = Counter(
    "gateway_provider_errors_total", "Provider call failures", ["provider", "kind"]
)
TOKENS = Counter("gateway_tokens_total", "Tokens processed", ["team", "model_alias", "direction"])
COST = Counter("gateway_cost_usd_total", "Estimated cost in USD", ["team", "model_alias"])
ERRORS = Counter("gateway_errors_total", "Errors returned to clients", ["type"])
CACHE = Counter("gateway_cache_requests_total", "Response cache lookups", ["result"])
GUARDRAIL = Counter(
    "gateway_guardrail_events_total", "Guardrail decisions", ["stage", "check", "action"]
)
BREAKER = Gauge("gateway_circuit_breaker_state", "0=closed 1=half_open 2=open", ["provider"])
RATE_LIMITED = Counter(
    "gateway_rate_limited_total", "Requests refused by limits", ["team", "reason"]
)
FALLBACKS = Counter("gateway_fallbacks_total", "Requests served by a fallback target", ["alias"])


def set_breaker_state(provider: str, state: str) -> None:
    """Record a circuit breaker state change."""
    BREAKER.labels(provider=provider).set(STATE_VALUE[state])


def observe_provider(provider: str, model: str, seconds: float) -> None:
    """Record one provider call's duration."""
    PROVIDER_LATENCY.labels(provider=provider, model=model).observe(seconds)


def provider_error(provider: str, kind: str) -> None:
    """Count a provider failure by kind."""
    PROVIDER_ERRORS.labels(provider=provider, kind=kind).inc()
