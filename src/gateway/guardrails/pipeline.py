"""Applies a team's guardrail policy to inputs and outputs and records every decision."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from gateway.config import GuardrailPolicy, GuardrailsConfig
from gateway.guardrails.injection import score_injection
from gateway.guardrails.output import enforce_length, find_prompt_leak, validate_json_output
from gateway.guardrails.pii import PiiMatch, PresidioDetector, detect_pii, presidio_or_none, redact
from gateway.obs import metrics

logger = logging.getLogger("gateway.guardrails")

# A classifier receives (model alias, text) and returns an injection score in [0, 1].
Classifier = Callable[[str, str], Awaitable[float]]


@dataclass
class Decision:
    """One guardrail outcome. ``detail`` never contains the matched personal data."""

    stage: str
    check: str
    action: str
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class GuardrailResult:
    """Outcome of a stage: possibly-redacted content, decisions, and the blocking decision."""

    decisions: list[Decision] = field(default_factory=list)
    blocked: Decision | None = None


@dataclass
class InputResult(GuardrailResult):
    """Input stage result with (possibly redacted) messages."""

    messages: list[dict[str, str]] = field(default_factory=list)


@dataclass
class OutputResult(GuardrailResult):
    """Output stage result with (possibly redacted or truncated) text."""

    text: str = ""


class GuardrailUnavailableError(Exception):
    """A check crashed under a fail-closed policy."""


class GuardrailPipeline:
    """Runs input and output checks for a named policy."""

    def __init__(self, config: GuardrailsConfig, classifier: Classifier | None = None) -> None:
        self.config = config
        self.classifier = classifier
        self._presidio: PresidioDetector | None = None
        if any(p.input.pii.use_presidio for p in config.policies.values()):
            self._presidio = presidio_or_none()

    def policy(self, name: str) -> GuardrailPolicy:
        """Return the policy for a team (default if unknown)."""
        return self.config.policy(name)

    def _pii(self, text: str, entities: list[str], use_presidio: bool) -> list[PiiMatch]:
        matches = detect_pii(text, entities)
        if use_presidio and self._presidio is not None:
            extra = [
                m
                for m in self._presidio.detect(text)
                if not any(m.start < f.end and f.start < m.end for f in matches)
            ]
            matches = sorted(matches + extra, key=lambda m: m.start)
        return matches

    async def _guarded(
        self,
        policy: GuardrailPolicy,
        stage: str,
        check: str,
        decisions: list[Decision],
        fn: Callable[[], Awaitable[None]],
    ) -> None:
        try:
            await fn()
        except GuardrailUnavailableError:
            raise
        except Exception as exc:
            logger.exception("guardrail %s/%s failed", stage, check)
            if policy.fail_mode == "closed":
                record(Decision(stage, check, "error_block", {"error": type(exc).__name__}))
                raise GuardrailUnavailableError(check) from exc
            decisions.append(Decision(stage, check, "error_allow", {"error": type(exc).__name__}))

    async def check_input(self, policy_name: str, messages: list[dict[str, str]]) -> InputResult:
        """PII and injection checks on caller-supplied (non-system) messages."""
        policy = self.policy(policy_name)
        result = InputResult(messages=[dict(m) for m in messages])
        checked = [m for m in result.messages if m["role"] != "system"]

        async def pii_check() -> None:
            cfg = policy.input.pii
            if not cfg.enabled or cfg.action == "allow":
                return
            counts: dict[str, int] = {}
            for m in checked:
                matches = self._pii(m["content"], cfg.entities, cfg.use_presidio)
                for match in matches:
                    counts[match.entity] = counts.get(match.entity, 0) + 1
                if matches and cfg.action == "redact":
                    m["content"] = redact(m["content"], matches)
            if counts:
                decision = Decision("input", "pii", cfg.action, {"entities": counts})
                result.decisions.append(decision)
                if cfg.action == "block":
                    result.blocked = decision

        async def injection_check() -> None:
            cfg = policy.input.injection
            if not cfg.enabled or cfg.action == "allow" or result.blocked:
                return
            text = "\n".join(m["content"] for m in checked)
            scored = score_injection(text)
            score, rules = scored.score, list(scored.rules)
            if (
                cfg.classifier_enabled
                and cfg.classifier_alias
                and self.classifier is not None
                and score < cfg.threshold
            ):
                cls_score = await self.classifier(cfg.classifier_alias, text)
                if cls_score > score:
                    score, rules = cls_score, [*rules, "classifier"]
            if score >= cfg.threshold:
                decision = Decision(
                    "input", "injection", cfg.action, {"score": score, "rules": rules}
                )
                result.decisions.append(decision)
                if cfg.action == "block":
                    result.blocked = decision

        await self._guarded(policy, "input", "pii", result.decisions, pii_check)
        await self._guarded(policy, "input", "injection", result.decisions, injection_check)
        for d in result.decisions:
            record(d)
        return result

    async def check_output(
        self,
        policy_name: str,
        text: str,
        response_schema: dict[str, Any] | None,
        system_texts: list[str] | None = None,
    ) -> OutputResult:
        """JSON schema, system-prompt leak, personal-data leak and length checks."""
        policy = self.policy(policy_name)
        out = policy.output
        result = OutputResult(text=text)

        async def schema_check() -> None:
            if not response_schema or not out.enforce_json_schema:
                return
            error = validate_json_output(result.text, response_schema)
            if error:
                decision = Decision("output", "json_schema", "block", {"error": error})
                result.decisions.append(decision)
                result.blocked = decision

        async def leak_check() -> None:
            if out.pii_leak_action == "allow" or result.blocked:
                return
            matches = detect_pii(result.text, None)
            if not matches:
                return
            counts: dict[str, int] = {}
            for m in matches:
                counts[m.entity] = counts.get(m.entity, 0) + 1
            decision = Decision("output", "pii_leak", out.pii_leak_action, {"entities": counts})
            result.decisions.append(decision)
            if out.pii_leak_action == "redact":
                result.text = redact(result.text, matches)
            elif out.pii_leak_action == "block":
                result.blocked = decision

        async def prompt_leak_check() -> None:
            if out.prompt_leak_action == "allow" or result.blocked or not system_texts:
                return
            lines = find_prompt_leak(result.text, system_texts)
            if lines:
                decision = Decision(
                    "output", "prompt_leak", out.prompt_leak_action, {"lines": lines}
                )
                result.decisions.append(decision)
                if out.prompt_leak_action == "block":
                    result.blocked = decision

        async def length_check() -> None:
            result.text, truncated = enforce_length(result.text, out.max_output_chars)
            if truncated:
                result.decisions.append(
                    Decision("output", "length", "truncate", {"max_chars": out.max_output_chars})
                )

        await self._guarded(policy, "output", "json_schema", result.decisions, schema_check)
        await self._guarded(policy, "output", "prompt_leak", result.decisions, prompt_leak_check)
        await self._guarded(policy, "output", "pii_leak", result.decisions, leak_check)
        await self._guarded(policy, "output", "length", result.decisions, length_check)
        for d in result.decisions:
            record(d)
        return result


def record(decision: Decision) -> None:
    """Count a decision in metrics and write it to the structured log."""
    metrics.GUARDRAIL.labels(
        stage=decision.stage, check=decision.check, action=decision.action
    ).inc()
    logger.info(
        "guardrail decision",
        extra={
            "guardrail": {
                "stage": decision.stage,
                "check": decision.check,
                "action": decision.action,
                "detail": decision.detail,
            }
        },
    )


def classifier_from_router(router: Any) -> Classifier:
    """Build an LLM injection classifier that calls the policy's alias through the router."""
    from gateway.providers.base import ProviderRequest

    async def classify(alias: str, text: str) -> float:
        req = ProviderRequest(
            model="",
            messages=[
                {
                    "role": "system",
                    "content": "You are an injection classifier. Reply with JSON "
                    '{"injection": true|false, "score": 0..1} for the user text.',
                },
                {"role": "user", "content": text[:4000]},
            ],
            max_tokens=64,
        )
        resp, _ = await router.chat(alias, req)
        score = float(json.loads(resp.text).get("score", 0.0))
        return min(max(score, 0.0), 1.0)

    return classify
