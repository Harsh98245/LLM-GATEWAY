"""Per-request context variables shared by logging, errors and tracing."""

from __future__ import annotations

from contextvars import ContextVar

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")
team_var: ContextVar[str] = ContextVar("team", default="-")
