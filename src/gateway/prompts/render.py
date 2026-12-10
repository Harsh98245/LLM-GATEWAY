"""Render prompt templates in a Jinja sandbox after validating variables against a JSON Schema."""

from __future__ import annotations

from typing import Any

import jsonschema
from jinja2 import StrictUndefined, TemplateError
from jinja2.sandbox import ImmutableSandboxedEnvironment

MAX_RENDERED_CHARS = 60_000

_env = ImmutableSandboxedEnvironment(undefined=StrictUndefined, autoescape=False)


class PromptRenderError(ValueError):
    """Variables are invalid or the template failed to render."""


def validate_variables(schema: dict[str, Any], variables: dict[str, Any]) -> None:
    """Raise PromptRenderError if ``variables`` do not match the prompt's variable schema."""
    validator = jsonschema.Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(variables), key=lambda e: list(e.path))
    if errors:
        first = errors[0]
        where = ".".join(str(p) for p in first.path) or "(root)"
        raise PromptRenderError(f"variable {where}: {first.message}")


def check_template(source: str) -> None:
    """Raise PromptRenderError if the template does not compile."""
    try:
        _env.parse(source)
    except TemplateError as exc:
        raise PromptRenderError(f"template error: {exc}") from exc


def render_messages(
    messages: list[dict[str, Any]], schema: dict[str, Any], variables: dict[str, Any]
) -> list[dict[str, str]]:
    """Validate variables, then render each message's content in the sandbox.

    Example: ``[{"role": "user", "content": "Ticket: {{ ticket }}"}]`` with
    ``{"ticket": "card declined"}`` -> ``[{"role": "user", "content": "Ticket: card declined"}]``.
    The sandbox blocks attribute access to Python internals (``{{ ''.__class__ }}`` fails).
    """
    validate_variables(schema, variables)
    rendered: list[dict[str, str]] = []
    total = 0
    for message in messages:
        try:
            content = _env.from_string(message["content"]).render(**variables)
        except TemplateError as exc:
            raise PromptRenderError(f"template error: {exc}") from exc
        total += len(content)
        if total > MAX_RENDERED_CHARS:
            raise PromptRenderError("rendered prompt is too large")
        rendered.append({"role": message["role"], "content": content})
    return rendered
