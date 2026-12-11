"""The request pipeline behind /v1/chat and /v1/embeddings.

Chat request steps (each has its own trace span):

1. auth                 FastAPI dependency (API key or JWT, scopes)
2. prompt.render        resolve name@version through the registry and render variables
3. alias check          alias exists, team may use it, live providers allowed
4. limits.check         rate limit, then reserve daily tokens + spend (hard stop)
5. guardrails.input     personal data redaction/blocking, prompt-injection detection
6. router.chat          provider call with timeouts, retries, circuit breaker, fallback
7. guardrails.output    JSON schema, personal-data leak, length
8. usage                settle the reservation, metrics, request log, guardrail events
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from gateway.api.errors import ProblemError
from gateway.api.schemas import (
    CacheInfo,
    CacheStatus,
    ChatMessageOut,
    ChatRequest,
    ChatResponse,
    Cost,
    EmbeddingItem,
    EmbeddingsRequest,
    EmbeddingsResponse,
    GuardrailDecisionOut,
    PromptRef,
    Usage,
)
from gateway.config import AliasConfig, GuardrailPolicy
from gateway.core.authn import Principal
from gateway.core.cache import CachedReply, cache_key
from gateway.core.pricing import estimate_cost, worst_case_cost
from gateway.core.quota import Reservation
from gateway.core.router import AliasNotFoundError, NoTargetsAvailableError, RouteInfo
from gateway.db.models import GuardrailEvent, RequestLog
from gateway.guardrails.output import StreamRedactor
from gateway.guardrails.pii import redact_text
from gateway.guardrails.pipeline import Decision, GuardrailUnavailableError
from gateway.guardrails.pipeline import record as record_decision
from gateway.obs import metrics
from gateway.obs.context import request_id_var
from gateway.obs.tracing import span
from gateway.prompts.registry import PromptError
from gateway.prompts.render import PromptRenderError, render_messages
from gateway.providers.base import (
    ProviderError,
    ProviderRequest,
    StreamEnd,
    StreamEvent,
    estimate_tokens,
)
from gateway.state import AppState

ROUTING_ERRORS = (AliasNotFoundError, NoTargetsAvailableError, ProviderError)


@dataclass
class PreparedChat:
    """Everything decided before the provider is called."""

    request_id: str
    principal: Principal
    alias: str
    alias_cfg: AliasConfig
    provider_req: ProviderRequest
    policy_name: str
    prompt: PromptRef | None = None
    variables: dict[str, Any] | None = None
    response_schema: dict[str, Any] | None = None
    warnings: list[str] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)
    decisions: list[Decision] = field(default_factory=list)
    reservation: Reservation | None = None
    started: float = field(default_factory=time.perf_counter)


@dataclass
class Completed:
    """A finished (non-streamed) provider reply after output checks."""

    text: str
    finish_reason: str
    input_tokens: int
    output_tokens: int
    cost: float
    info: RouteInfo


def deprecation_headers(cfg: AliasConfig) -> dict[str, str]:
    """Deprecation/Sunset headers for a deprecated alias (empty dict otherwise)."""
    if not cfg.deprecated:
        return {}
    headers = {"Deprecation": "true"}
    if cfg.sunset:
        headers["Sunset"] = cfg.sunset
    return headers


def map_routing_error(exc: Exception) -> ProblemError:
    """Translate router/provider failures into problem+json errors."""
    if isinstance(exc, AliasNotFoundError):
        return ProblemError(404, "model-not-found", "Unknown model alias", str(exc))
    if isinstance(exc, NoTargetsAvailableError):
        metrics.ERRORS.labels(type="upstream_unavailable").inc()
        if exc.all_open:
            return ProblemError(
                503,
                "upstream-unavailable",
                "All providers for this model are unavailable",
                "Circuit breakers are open; retry later.",
                {"Retry-After": "10"},
            )
        return ProblemError(
            502, "upstream-error", "All providers for this model failed", "; ".join(exc.errors)
        )
    if isinstance(exc, ProviderError):
        metrics.ERRORS.labels(type=f"provider_{exc.kind}").inc()
        if exc.kind == "invalid_request":
            return ProblemError(
                400, "upstream-rejected-request", "The provider rejected the request", str(exc)
            )
        return ProblemError(502, "upstream-error", "Provider error", exc.kind)
    raise exc


def _decisions_out(decisions: list[Decision]) -> list[GuardrailDecisionOut]:
    return [
        GuardrailDecisionOut(stage=d.stage, check=d.check, action=d.action, detail=d.detail)
        for d in decisions
    ]


def _system_texts(req: ProviderRequest) -> list[str]:
    return [m["content"] for m in req.messages if m["role"] == "system"]


def _output_blocks(
    policy: GuardrailPolicy, schema: dict[str, Any] | None, system_texts: list[str]
) -> bool:
    """True if output checks may refuse the reply, so streaming must be buffered.

    Covers a blocking PII policy, an enforced JSON schema, and the system-prompt leak
    check (which needs the whole reply). Requests without a system prompt stream live.
    """
    return (
        policy.output.pii_leak_action == "block"
        or bool(schema and policy.output.enforce_json_schema)
        or bool(system_texts and policy.output.prompt_leak_action == "block")
    )


class ChatService:
    """Runs chat and embedding requests through every gateway step."""

    def __init__(self, state: AppState) -> None:
        self.state = state

    # ----- shared helpers ------------------------------------------------------------
    def _check_alias(self, principal: Principal, alias: str, kind: str) -> AliasConfig:
        cfg = self.state.config.models.aliases.get(alias)
        if cfg is None or cfg.kind != kind:
            raise ProblemError(404, "model-not-found", "Unknown model alias", alias)
        if not principal.team.can_use_alias(alias):
            raise ProblemError(403, "model-not-allowed", "Your team may not use this model", alias)
        if self.state.config.models.is_live_alias(alias) and not (
            self.state.settings.enable_live_providers and principal.team.allow_live
        ):
            raise ProblemError(
                403,
                "live-provider-disabled",
                "Live providers are not enabled for this team",
                "Needs GATEWAY_ENABLE_LIVE_PROVIDERS=true and allow_live on the team.",
            )
        return cfg

    async def _enforce_limits(self, p: PreparedChat, input_tokens: int, max_out: int) -> None:
        """Rate limit, then reserve daily tokens and spend (hard stop). Fails closed."""
        team = p.principal.team
        try:
            with span("limits.check", team=team.name):
                decision = await self.state.limiter.check(team.id, team.rpm)
                p.headers["X-RateLimit-Limit"] = str(decision.limit)
                p.headers["X-RateLimit-Remaining"] = str(decision.remaining)
                if not decision.allowed:
                    metrics.RATE_LIMITED.labels(team=team.name, reason="rpm").inc()
                    raise ProblemError(
                        429,
                        "rate-limited",
                        "Too many requests",
                        f"Team limit is {decision.limit} requests per minute.",
                        {"Retry-After": str(decision.retry_after_s), **p.headers},
                    )
                price = max(
                    (
                        self.state.config.models.price_for(t.provider, t.model)
                        for t in p.alias_cfg.targets
                    ),
                    key=lambda pr: pr.input_per_mtok + pr.output_per_mtok,
                )
                p.reservation = await self.state.quotas.reserve(
                    team, input_tokens + max_out, worst_case_cost(price, input_tokens, max_out)
                )
        except ProblemError:
            raise
        except Exception as exc:  # Redis down: limits cannot be checked, so refuse.
            metrics.ERRORS.labels(type="limits_unavailable").inc()
            raise ProblemError(
                503,
                "limits-unavailable",
                "Rate limits cannot be checked right now",
                headers={"Retry-After": "5"},
            ) from exc

    async def _settle(self, p: PreparedChat, tokens: int, cost: float) -> None:
        if p.reservation is not None:
            try:
                await self.state.quotas.settle(p.reservation, tokens, cost)
            except Exception:  # best effort; the reserved amount stays counted (safe side)
                metrics.ERRORS.labels(type="quota_settle_failed").inc()

    def _cost(self, provider: str, model: str, tokens_in: int, tokens_out: int) -> float:
        price = self.state.config.models.price_for(provider, model)
        return estimate_cost(price, tokens_in, tokens_out)

    def _store_decisions(self, p: PreparedChat, decisions: list[Decision]) -> None:
        for d in decisions:
            self.state.usage.add(
                GuardrailEvent(
                    request_id=p.request_id,
                    team_id=p.principal.team.id,
                    stage=d.stage,
                    check_name=d.check,
                    action=d.action,
                    detail=d.detail,
                )
            )

    def _record(
        self,
        p: PreparedChat,
        *,
        endpoint: str,
        info: RouteInfo | None,
        tokens_in: int = 0,
        tokens_out: int = 0,
        cost: float = 0.0,
        status: str = "ok",
        error_type: str | None = None,
        cache_status: CacheStatus = "bypass",
    ) -> None:
        team = p.principal.team.name
        latency = time.perf_counter() - p.started
        metrics.REQUESTS.labels(route=endpoint, status=status, team=team).inc()
        metrics.REQUEST_LATENCY.labels(route=endpoint, model_alias=p.alias, team=team).observe(
            latency
        )
        metrics.TOKENS.labels(team=team, model_alias=p.alias, direction="in").inc(tokens_in)
        metrics.TOKENS.labels(team=team, model_alias=p.alias, direction="out").inc(tokens_out)
        metrics.COST.labels(team=team, model_alias=p.alias).inc(cost)
        if error_type:
            metrics.ERRORS.labels(type=error_type).inc()
        self.state.usage.add(
            RequestLog(
                id=p.request_id,
                team_id=p.principal.team.id,
                key_prefix=p.principal.key_prefix,
                endpoint=endpoint,
                model_alias=p.alias,
                provider=info.provider if info else "",
                model=info.model if info else "",
                prompt_name=p.prompt.name if p.prompt else None,
                prompt_version=p.prompt.version if p.prompt else None,
                input_tokens=tokens_in,
                output_tokens=tokens_out,
                cost_usd=cost,
                latency_ms=latency * 1000,
                status=status,
                error_type=error_type,
                cache_status=cache_status,
                fallback_used=bool(info and info.fallback_used),
            )
        )

    def _response(
        self, p: PreparedChat, done: Completed, cache_status: CacheStatus
    ) -> ChatResponse:
        return ChatResponse(
            id=p.request_id,
            request_id=p.request_id,
            created=int(time.time()),
            model=p.alias,
            provider=done.info.provider,
            provider_model=done.info.model,
            prompt=p.prompt,
            output=ChatMessageOut(content=done.text),
            finish_reason=done.finish_reason,
            usage=Usage(
                input_tokens=done.input_tokens,
                output_tokens=done.output_tokens,
                total_tokens=done.input_tokens + done.output_tokens,
            ),
            cost=Cost(
                estimated_usd=done.cost,
                pricing_verified=self.state.config.models.pricing_verified,
            ),
            cache=CacheInfo(status=cache_status),
            guardrails=_decisions_out(p.decisions),
            fallback_used=done.info.fallback_used,
            attempts=done.info.attempts,
            latency_ms=round((time.perf_counter() - p.started) * 1000, 2),
            warnings=p.warnings,
        )

    # ----- chat: preparation ---------------------------------------------------------
    async def prepare(self, principal: Principal, req: ChatRequest) -> PreparedChat:
        """Steps 2-5: prompt, alias, limits and input guardrails (no provider call yet)."""
        request_id = request_id_var.get()
        messages: list[dict[str, str]] = []
        prompt_ref: PromptRef | None = None
        warnings: list[str] = []
        response_schema = req.response_format.json_schema if req.response_format else None
        default_alias = "chat-default"
        if req.prompt:
            with span("prompt.render", prompt=req.prompt):
                try:
                    row, prompt_warnings = await self.state.prompts.resolve(
                        req.prompt,
                        sticky_key=req.user or request_id,
                        allow_draft=principal.has_scope("eval"),
                    )
                    messages = render_messages(row.messages, row.variables_schema, req.variables)
                except PromptError as exc:
                    raise ProblemError(exc.code, exc.slug, "Prompt error", str(exc)) from exc
                except PromptRenderError as exc:
                    raise ProblemError(
                        422, "prompt-variables-invalid", "Prompt could not be rendered", str(exc)
                    ) from exc
            prompt_ref = PromptRef(name=row.name, version=row.version)
            warnings.extend(prompt_warnings)
            default_alias = row.default_model or default_alias
            response_schema = response_schema or row.response_schema
        elif req.variables:
            raise ProblemError(422, "validation-error", "variables need a prompt reference")
        messages += [m.model_dump() for m in req.messages]
        if not messages:
            raise ProblemError(422, "validation-error", "Send messages or a prompt reference")
        if len(messages) > self.state.settings.max_messages:
            raise ProblemError(422, "validation-error", "Too many messages")
        alias = req.model or default_alias
        cfg = self._check_alias(principal, alias, "chat")
        p = PreparedChat(
            request_id=request_id,
            principal=principal,
            alias=alias,
            alias_cfg=cfg,
            provider_req=ProviderRequest(
                model="",
                messages=messages,
                max_tokens=req.max_tokens,
                temperature=req.temperature,
                stop=req.stop,
            ),
            policy_name=principal.team.guardrail_policy,
            prompt=prompt_ref,
            variables=dict(req.variables) if req.prompt else None,
            response_schema=response_schema,
            warnings=warnings,
            headers=deprecation_headers(cfg),
        )
        if cfg.deprecated:
            p.warnings.append(f"model alias {alias} is deprecated (sunset {cfg.sunset})")
        # Conservative input estimate (1 token per 2 chars) so the reservation is an upper bound.
        est_input = sum(len(m["content"]) for m in messages) // 2 + 8 * len(messages)
        await self._enforce_limits(p, est_input, req.max_tokens)
        await self._input_guardrails(p)
        return p

    async def _input_guardrails(self, p: PreparedChat) -> None:
        try:
            with span("guardrails.input", policy=p.policy_name):
                result = await self.state.guardrails.check_input(
                    p.policy_name, p.provider_req.messages
                )
        except GuardrailUnavailableError as exc:
            await self._settle(p, 0, 0.0)
            self._record(
                p, endpoint="chat", info=None, status="error", error_type="guardrail-unavailable"
            )
            raise ProblemError(
                503,
                "guardrail-unavailable",
                "A safety check is unavailable",
                str(exc),
                {"Retry-After": "5"},
            ) from exc
        p.decisions.extend(result.decisions)
        p.provider_req.messages = result.messages
        self._store_decisions(p, result.decisions)
        if result.blocked:
            await self._settle(p, 0, 0.0)
            self._record(
                p, endpoint="chat", info=None, status="blocked", error_type="input-blocked"
            )
            raise ProblemError(
                400,
                "input-blocked",
                "The request was blocked by a guardrail",
                f"{result.blocked.check} policy: {result.blocked.action}",
                guardrails=[d.model_dump() for d in _decisions_out(result.decisions)],
            )

    # ----- chat: provider call + output checks ------------------------------------------
    async def _call_and_check(self, p: PreparedChat, endpoint: str) -> Completed:
        """Steps 6-8 for a non-streamed reply. Raises ProblemError on failure or block."""
        try:
            with span("router.chat", alias=p.alias):
                result, info = await self.state.router.chat(p.alias, p.provider_req)
        except ROUTING_ERRORS as exc:
            await self._settle(p, 0, 0.0)
            problem = map_routing_error(exc)
            self._record(p, endpoint=endpoint, info=None, status="error", error_type=problem.slug)
            raise problem from exc
        cost = self._cost(info.provider, info.model, result.input_tokens, result.output_tokens)
        await self._settle(p, result.input_tokens + result.output_tokens, cost)
        try:
            with span("guardrails.output", policy=p.policy_name):
                checked = await self.state.guardrails.check_output(
                    p.policy_name, result.text, p.response_schema, _system_texts(p.provider_req)
                )
        except GuardrailUnavailableError as exc:
            self._record(
                p,
                endpoint=endpoint,
                info=info,
                tokens_in=result.input_tokens,
                tokens_out=result.output_tokens,
                cost=cost,
                status="error",
                error_type="guardrail-unavailable",
            )
            raise ProblemError(
                503,
                "guardrail-unavailable",
                "A safety check is unavailable",
                str(exc),
                {"Retry-After": "5"},
            ) from exc
        p.decisions.extend(checked.decisions)
        self._store_decisions(p, checked.decisions)
        if checked.blocked:
            blocked = checked.blocked
            slug = "output-invalid" if blocked.check == "json_schema" else "output-blocked"
            self._record(
                p,
                endpoint=endpoint,
                info=info,
                tokens_in=result.input_tokens,
                tokens_out=result.output_tokens,
                cost=cost,
                status="blocked",
                error_type=slug,
            )
            raise ProblemError(
                502 if slug == "output-invalid" else 422,
                slug,
                "The model output failed a guardrail",
                f"{blocked.check}: {blocked.detail.get('error', blocked.action)}",
                guardrails=[d.model_dump() for d in _decisions_out(checked.decisions)],
            )
        return Completed(
            checked.text,
            result.finish_reason,
            result.input_tokens,
            result.output_tokens,
            cost,
            info,
        )

    async def complete(
        self, principal: Principal, req: ChatRequest
    ) -> tuple[ChatResponse, dict[str, str]]:
        """Run a non-streaming chat request end to end (with the optional response cache)."""
        p = await self.prepare(principal, req)
        status: CacheStatus = "bypass"
        key: str | None = None
        if req.cache:
            key = self._cache_key(p)
            cached = await self.state.cache.get(key)
            if cached is not None:
                # No provider call: release the reservation and charge nothing.
                await self._settle(p, 0, 0.0)
                done = Completed(
                    cached.text,
                    cached.finish_reason,
                    cached.input_tokens,
                    cached.output_tokens,
                    0.0,
                    RouteInfo(cached.provider, cached.model, attempts=0, fallback_used=False),
                )
                self._record(p, endpoint="chat", info=done.info, cache_status="hit")
                await self._capture(p, done.text)
                return self._response(p, done, "hit"), self._headers(p, done, "hit")
            status = "miss"
        done = await self._call_and_check(p, "chat")
        if key is not None:
            await self.state.cache.put(
                key,
                CachedReply(
                    done.text,
                    done.finish_reason,
                    done.input_tokens,
                    done.output_tokens,
                    done.info.provider,
                    done.info.model,
                ),
            )
        self._record(
            p,
            endpoint="chat",
            info=done.info,
            tokens_in=done.input_tokens,
            tokens_out=done.output_tokens,
            cost=done.cost,
            cache_status=status,
        )
        await self._capture(p, done.text)
        return self._response(p, done, status), self._headers(p, done, status)

    async def _capture(self, p: PreparedChat, text: str) -> None:
        """Keep the redacted payload for the feedback loop (best effort)."""
        candidate = await self.state.traces.capture(
            {
                "request_id": p.request_id,
                "team_id": p.principal.team.id,
                "prompt_name": p.prompt.name if p.prompt else None,
                "prompt_version": p.prompt.version if p.prompt else None,
                "model_alias": p.alias,
                "variables": p.variables,
                "messages": p.provider_req.messages,
                "output": text,
            }
        )
        if candidate is not None:
            self.state.usage.add(candidate)

    def _headers(self, p: PreparedChat, done: Completed, cache: CacheStatus) -> dict[str, str]:
        return {
            **p.headers,
            "X-Model-Used": f"{done.info.provider}/{done.info.model}",
            "X-Cache": cache,
        }

    def _cache_key(self, p: PreparedChat) -> str:
        r = p.provider_req
        return cache_key(
            p.principal.team.id,
            {
                "alias": p.alias,
                "prompt": f"{p.prompt.name}@{p.prompt.version}" if p.prompt else None,
                "messages": r.messages,
                "max_tokens": r.max_tokens,
                "temperature": r.temperature,
                "stop": r.stop,
                "schema": p.response_schema,
                "policy": p.policy_name,
            },
        )

    # ----- chat: streaming ---------------------------------------------------------------
    async def stream(
        self, principal: Principal, req: ChatRequest
    ) -> tuple[AsyncIterator[str], dict[str, str]]:
        """Open a streaming chat. Errors before the first token become normal problem responses.

        When output checks can refuse the reply (blocking PII policy or an enforced JSON
        schema), the reply is generated in full, checked, and then sent as SSE events.
        """
        p = await self.prepare(principal, req)
        policy = self.state.guardrails.policy(p.policy_name)
        if _output_blocks(policy, p.response_schema, _system_texts(p.provider_req)):
            done = await self._call_and_check(p, "chat_stream")
            self._record(
                p,
                endpoint="chat_stream",
                info=done.info,
                tokens_in=done.input_tokens,
                tokens_out=done.output_tokens,
                cost=done.cost,
            )
            headers = {
                **p.headers,
                "X-Model-Used": f"{done.info.provider}/{done.info.model}",
                "X-Cache": "bypass",
                "X-Stream-Buffered": "true",
            }
            await self._capture(p, done.text)
            return self._buffered_sse(p, done), headers
        try:
            events, info = await self.state.router.stream(p.alias, p.provider_req)
        except ROUTING_ERRORS as exc:
            await self._settle(p, 0, 0.0)
            problem = map_routing_error(exc)
            self._record(
                p, endpoint="chat_stream", info=None, status="error", error_type=problem.slug
            )
            raise problem from exc
        headers = {
            **p.headers,
            "X-Model-Used": f"{info.provider}/{info.model}",
            "X-Cache": "bypass",
        }
        return self._live_sse(p, info, events, policy), headers

    def _meta(self, p: PreparedChat, info: RouteInfo) -> str:
        return _sse_event(
            "meta",
            {
                "id": p.request_id,
                "model": p.alias,
                "provider": info.provider,
                "provider_model": info.model,
            },
        )

    async def _buffered_sse(self, p: PreparedChat, done: Completed) -> AsyncIterator[str]:
        yield self._meta(p, done.info)
        words = done.text.split(" ")
        for i, word in enumerate(words):
            yield _sse_event("delta", {"text": word if i == 0 else " " + word})
        yield _sse_event("done", self._response(p, done, "bypass").model_dump())

    async def _live_sse(
        self,
        p: PreparedChat,
        info: RouteInfo,
        events: AsyncIterator[StreamEvent],
        policy: GuardrailPolicy,
    ) -> AsyncIterator[str]:
        redactor = StreamRedactor() if policy.output.pii_leak_action == "redact" else None
        max_chars = policy.output.max_output_chars
        raw: list[str] = []
        sent_chars = 0
        end: StreamEnd | None = None
        truncated = False
        settled = False

        def emit(text: str) -> str | None:
            nonlocal sent_chars, truncated
            if not text or truncated:
                return None
            if sent_chars + len(text) > max_chars:
                text = text[: max_chars - sent_chars]
                truncated = True
            sent_chars += len(text)
            return _sse_event("delta", {"text": text}) if text else None

        try:
            yield self._meta(p, info)
            try:
                async for event in events:
                    if isinstance(event, StreamEnd):
                        end = event
                        continue
                    raw.append(event.text)
                    out = emit(redactor.feed(event.text) if redactor else event.text)
                    if out:
                        yield out
                    if truncated:
                        break
                if redactor and not truncated:
                    out = emit(redactor.flush())
                    if out:
                        yield out
            except ProviderError as exc:
                problem = map_routing_error(exc)
                used_in = sum(estimate_tokens(m["content"]) for m in p.provider_req.messages)
                used_out = estimate_tokens("".join(raw)) if raw else 0
                await self._settle(
                    p, used_in + used_out, self._cost(info.provider, info.model, used_in, used_out)
                )
                settled = True
                self._record(
                    p,
                    endpoint="chat_stream",
                    info=info,
                    tokens_in=used_in,
                    tokens_out=used_out,
                    status="error",
                    error_type=problem.slug,
                )
                yield _sse_event("error", problem.to_dict())
                return
            text = "".join(raw)
            tokens_in = (
                end.input_tokens
                if end and end.input_tokens
                else sum(estimate_tokens(m["content"]) for m in p.provider_req.messages)
            )
            tokens_out = end.output_tokens if end and end.output_tokens else estimate_tokens(text)
            cost = self._cost(info.provider, info.model, tokens_in, tokens_out)
            await self._settle(p, tokens_in + tokens_out, cost)
            settled = True
            # Decisions are worked out on the full raw text; the deltas already sent were
            # redacted/truncated on the fly, so the final text mirrors what was sent.
            final_text, matches = redact_text(text) if redactor else (text, [])
            decisions: list[Decision] = []
            if matches:
                counts: dict[str, int] = {}
                for m in matches:
                    counts[m.entity] = counts.get(m.entity, 0) + 1
                decisions.append(Decision("output", "pii_leak", "redact", {"entities": counts}))
            if truncated:
                final_text = final_text[:max_chars]
                decisions.append(Decision("output", "length", "truncate", {"max_chars": max_chars}))
            for d in decisions:
                record_decision(d)
            p.decisions.extend(decisions)
            self._store_decisions(p, decisions)
            self._record(
                p,
                endpoint="chat_stream",
                info=info,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                cost=cost,
            )
            done = Completed(
                final_text,
                "length" if truncated else (end.finish_reason if end else "stop"),
                tokens_in,
                tokens_out,
                cost,
                info,
            )
            await self._capture(p, final_text)
            yield _sse_event("done", self._response(p, done, "bypass").model_dump())
        finally:
            if not settled:  # the client went away mid-stream: count what was used so far
                used_in = sum(estimate_tokens(m["content"]) for m in p.provider_req.messages)
                used_out = estimate_tokens("".join(raw)) if raw else 0
                await self._settle(
                    p, used_in + used_out, self._cost(info.provider, info.model, used_in, used_out)
                )

    # ----- embeddings ------------------------------------------------------------------
    async def embed(
        self, principal: Principal, req: EmbeddingsRequest
    ) -> tuple[EmbeddingsResponse, dict[str, str]]:
        """Embed one or more texts (rate limits and quotas apply; no guardrails)."""
        cfg = self._check_alias(principal, req.model, "embedding")
        inputs = [req.input] if isinstance(req.input, str) else list(req.input)
        p = PreparedChat(
            request_id=request_id_var.get(),
            principal=principal,
            alias=req.model,
            alias_cfg=cfg,
            provider_req=ProviderRequest(model="", messages=[]),
            policy_name=principal.team.guardrail_policy,
            headers=deprecation_headers(cfg),
        )
        await self._enforce_limits(p, sum(len(t) for t in inputs) // 2 + len(inputs), 0)
        try:
            with span("router.embed", alias=req.model, inputs=len(inputs)):
                result, info = await self.state.router.embed(req.model, inputs)
        except ROUTING_ERRORS as exc:
            await self._settle(p, 0, 0.0)
            problem = map_routing_error(exc)
            self._record(
                p, endpoint="embeddings", info=None, status="error", error_type=problem.slug
            )
            raise problem from exc
        cost = self._cost(info.provider, info.model, result.input_tokens, 0)
        await self._settle(p, result.input_tokens, cost)
        self._record(p, endpoint="embeddings", info=info, tokens_in=result.input_tokens, cost=cost)
        response = EmbeddingsResponse(
            request_id=p.request_id,
            data=[EmbeddingItem(index=i, embedding=v) for i, v in enumerate(result.vectors)],
            model=req.model,
            provider=info.provider,
            provider_model=info.model,
            usage=Usage(
                input_tokens=result.input_tokens, output_tokens=0, total_tokens=result.input_tokens
            ),
            cost=Cost(
                estimated_usd=cost, pricing_verified=self.state.config.models.pricing_verified
            ),
            fallback_used=info.fallback_used,
        )
        return response, {**p.headers, "X-Model-Used": f"{info.provider}/{info.model}"}


def _sse_event(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"
