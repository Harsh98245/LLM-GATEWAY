"""GET /v1/usage: per-day usage and cost for the caller's team."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import case, func, select

from gateway.api.deps import get_principal, get_state
from gateway.api.errors import ProblemError
from gateway.core.authn import Principal
from gateway.db.models import RequestLog, Team
from gateway.state import AppState

router = APIRouter(prefix="/v1", tags=["usage"])


class UsageRow(BaseModel):
    """Aggregated usage for one day and model alias."""

    day: str
    model_alias: str
    requests: int
    errors: int
    cache_hits: int
    input_tokens: int
    output_tokens: int
    cost_usd: float


class QuotaToday(BaseModel):
    """Today's (UTC) usage against the team's daily limits, from Redis."""

    tokens_used: int
    tokens_limit: int
    spend_used_usd: float
    spend_limit_usd: float


class UsageReport(BaseModel):
    """Response of GET /v1/usage."""

    team: str
    quota_today: QuotaToday | None = None
    days: int
    rows: list[UsageRow]
    total_requests: int
    total_cost_usd: float
    pricing_verified: bool


@router.get("/usage", response_model=UsageReport)
async def get_usage(
    days: int = Query(default=7, ge=1, le=90),
    team: str | None = Query(default=None, description="Admins may query another team by name"),
    principal: Principal = Depends(get_principal),
    state: AppState = Depends(get_state),
) -> UsageReport:
    """Usage for the last ``days`` days (UTC). Logs are written in batches, so allow ~1 s lag."""
    await state.usage.flush()
    team_id, team_name = principal.team.id, principal.team.name
    if team and team != principal.team.name:
        if not principal.has_scope("admin"):
            raise ProblemError(
                403, "insufficient-scope", "Forbidden", "Only admins may query other teams."
            )
        async with state.db.session() as s:
            row = (await s.execute(select(Team).where(Team.name == team))).scalar_one_or_none()
        if row is None:
            raise ProblemError(404, "not-found", "Team not found")
        team_id, team_name = row.id, row.name
        team_info = await state.auth.get_team(row.id)
    else:
        team_info = principal.team
    since = datetime.now(UTC) - timedelta(days=days)
    day = func.date(RequestLog.created_at)
    stmt = (
        select(
            day.label("day"),
            RequestLog.model_alias,
            func.count().label("requests"),
            func.sum(case((RequestLog.status != "ok", 1), else_=0)).label("errors"),
            func.sum(case((RequestLog.cache_status == "hit", 1), else_=0)).label("hits"),
            func.coalesce(func.sum(RequestLog.input_tokens), 0),
            func.coalesce(func.sum(RequestLog.output_tokens), 0),
            func.coalesce(func.sum(RequestLog.cost_usd), 0.0),
        )
        .where(RequestLog.team_id == team_id, RequestLog.created_at >= since)
        .group_by(day, RequestLog.model_alias)
        .order_by(day, RequestLog.model_alias)
    )
    async with state.db.session() as s:
        result = (await s.execute(stmt)).all()
    rows = [
        UsageRow(
            day=str(r[0]),
            model_alias=r[1],
            requests=int(r[2]),
            errors=int(r[3] or 0),
            cache_hits=int(r[4] or 0),
            input_tokens=int(r[5]),
            output_tokens=int(r[6]),
            cost_usd=round(float(r[7]), 6),
        )
        for r in result
    ]
    status = await state.quotas.status(team_info)
    return UsageReport(
        team=team_name,
        quota_today=QuotaToday(
            tokens_used=status.tokens_used,
            tokens_limit=status.tokens_limit,
            spend_used_usd=round(status.spend_used_usd, 6),
            spend_limit_usd=status.spend_limit_usd,
        ),
        days=days,
        rows=rows,
        total_requests=sum(r.requests for r in rows),
        total_cost_usd=round(sum(r.cost_usd for r in rows), 6),
        pricing_verified=state.config.models.pricing_verified,
    )
