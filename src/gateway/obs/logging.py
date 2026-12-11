"""Structured JSON logs with request id, team and trace id, and redaction of secrets and
personal data before anything is written.

Prompts and model outputs are never logged by the gateway itself; the redaction filter
is a second line of defence for anything that slips into a log message or ``extra``.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import time
from typing import Any

from gateway.guardrails.pii import redact_text
from gateway.obs.context import request_id_var, team_var
from gateway.obs.tracing import current_trace_id

SECRET_PATTERNS = [
    re.compile(r"lgw_[0-9a-f]{8}_[A-Za-z0-9_-]{20,64}"),  # gateway API keys
    re.compile(r"sk-ant-[A-Za-z0-9_-]{10,}"),  # Anthropic keys
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),  # OpenAI-style keys
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{16,}"),  # bearer tokens / JWTs
    re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),  # JWTs
]
_STD_ATTRS = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "taskName"}


def scrub(text: str) -> str:
    """Remove secrets and personal data from a string."""
    for pattern in SECRET_PATTERNS:
        text = pattern.sub("[REDACTED_SECRET]", text)
    return redact_text(text)[0]


def _scrub_value(value: Any) -> Any:
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, dict):
        return {k: _scrub_value(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_scrub_value(v) for v in value]
    return value


class JsonFormatter(logging.Formatter):
    """One JSON object per line with correlation ids; every string value is scrubbed."""

    def format(self, record: logging.LogRecord) -> str:
        """Render ``record`` as scrubbed JSON with request, team and trace ids."""
        entry: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))
            + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "request_id": request_id_var.get(),
            "team": team_var.get(),
            "trace_id": current_trace_id(),
        }
        for key, value in record.__dict__.items():
            if key not in _STD_ATTRS and not key.startswith("_"):
                entry[key] = value
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(_scrub_value(entry), default=str)


class TextFormatter(logging.Formatter):
    """Readable single-line format for local development (also scrubbed)."""

    def format(self, record: logging.LogRecord) -> str:
        """Render ``record`` as one scrubbed, human-readable line."""
        base = (
            f"{time.strftime('%H:%M:%S', time.localtime(record.created))} "
            f"{record.levelname:<7} {record.name} [{request_id_var.get()}] {record.getMessage()}"
        )
        if record.exc_info:
            base += "\n" + self.formatException(record.exc_info)
        return scrub(base)


def setup_logging(level: str = "INFO", json_logs: bool = True) -> None:
    """Send all logs to stdout through the scrubbing formatter."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if json_logs else TextFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
    for noisy in ("uvicorn.access", "httpx", "httpcore"):
        logging.getLogger(noisy).setLevel("WARNING")
    logging.getLogger("uvicorn.error").handlers[:] = []
    logging.getLogger("uvicorn.error").propagate = True


class AccessLogMiddleware:
    """One structured log line per request: method, path, status, latency (no bodies)."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.log = logging.getLogger("gateway.access")

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = time.perf_counter()
        status = 500

        async def send_wrapper(message: Any) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            if scope["path"] not in ("/healthz", "/metrics"):
                self.log.info(
                    "request",
                    extra={
                        "http": {
                            "method": scope["method"],
                            "path": scope["path"],
                            "status": status,
                            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
                        }
                    },
                )
