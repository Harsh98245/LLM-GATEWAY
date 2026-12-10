"""OpenTelemetry tracing: setup, a span helper, and an ASGI middleware for server spans."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from opentelemetry import propagate, trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Span, SpanKind, Status, StatusCode
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from gateway.obs.context import request_id_var

# A proxy tracer: it forwards to whichever provider setup_tracing installs later.
_tracer = trace.get_tracer("llm-gateway")
_configured = False


def setup_tracing(service_name: str, otlp_endpoint: str | None, sample_rate: float = 1.0) -> None:
    """Install a tracer provider that exports spans over OTLP/HTTP (if an endpoint is set)."""
    global _configured
    if _configured or not otlp_endpoint:
        return
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased

    provider = TracerProvider(
        resource=Resource.create({"service.name": service_name}),
        sampler=ParentBased(TraceIdRatioBased(sample_rate)),
    )
    endpoint = otlp_endpoint.rstrip("/")
    if not endpoint.endswith("/v1/traces"):
        endpoint += "/v1/traces"
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
    trace.set_tracer_provider(provider)
    _configured = True


@contextmanager
def span(name: str, **attributes: Any) -> Iterator[Span]:
    """Start a child span with attributes; exceptions are recorded and re-raised."""
    with _tracer.start_as_current_span(name) as s:
        for key, value in attributes.items():
            if value is not None:
                s.set_attribute(f"gateway.{key}", value)
        yield s


def current_trace_id() -> str:
    """Hex trace id of the active span, or '-' when tracing is off."""
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx.is_valid else "-"


class TracingMiddleware:
    """Creates one server span per HTTP request and continues incoming W3C trace context."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        carrier = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope.get("headers", [])}
        ctx = propagate.extract(carrier)
        name = f"{scope['method']} {scope['path']}"
        with _tracer.start_as_current_span(name, context=ctx, kind=SpanKind.SERVER) as s:
            s.set_attribute("http.request.method", scope["method"])
            s.set_attribute("url.path", scope["path"])
            s.set_attribute("gateway.request_id", request_id_var.get())

            async def send_wrapper(message: Message) -> None:
                if message["type"] == "http.response.start":
                    status = int(message["status"])
                    s.set_attribute("http.response.status_code", status)
                    if status >= 500:
                        s.set_status(Status(StatusCode.ERROR))
                await send(message)

            await self.app(scope, receive, send_wrapper)
