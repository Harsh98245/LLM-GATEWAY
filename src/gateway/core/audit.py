"""Append-only audit trail for administrative actions."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from gateway.db.models import AuditLog


def record_audit(
    session: AsyncSession,
    actor: str,
    action: str,
    target: str,
    detail: dict[str, Any] | None = None,
) -> None:
    """Add an audit row to the session (committed with the caller's transaction)."""
    session.add(AuditLog(actor=actor, action=action, target=target, detail=detail or {}))
