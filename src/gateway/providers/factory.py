"""Build provider adapters from configuration. Live providers need an explicit opt-in."""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping

from gateway.config import ModelsConfig, Settings
from gateway.core.ssrf import validate_base_url
from gateway.providers.base import Provider
from gateway.providers.fake import FakeProvider

logger = logging.getLogger("gateway.providers")


def build_providers(
    models: ModelsConfig, settings: Settings, env: Mapping[str, str] | None = None
) -> dict[str, Provider]:
    """Create adapters. Live providers are skipped unless enabled and their key is present."""
    env = os.environ if env is None else env
    providers: dict[str, Provider] = {}
    for name, cfg in models.providers.items():
        if cfg.type == "fake":
            providers[name] = FakeProvider(
                name,
                cfg,
                latency_override_ms=settings.fake_latency_ms,
                error_rate_override=settings.fake_error_rate,
            )
            continue
        if not settings.enable_live_providers:
            continue
        api_key = env.get(cfg.api_key_env or "", "")
        if not api_key:
            logger.warning("live provider %s skipped: %s is not set", name, cfg.api_key_env)
            continue
        assert cfg.base_url is not None
        base_url = validate_base_url(cfg.base_url, models.allowed_base_urls)
        if cfg.type == "anthropic":
            from gateway.providers.anthropic import AnthropicProvider

            providers[name] = AnthropicProvider(name, cfg, api_key, base_url)
        else:
            from gateway.providers.openai_compat import OpenAICompatProvider

            providers[name] = OpenAICompatProvider(name, cfg, api_key, base_url)
    return providers
