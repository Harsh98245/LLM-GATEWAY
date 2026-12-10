from pathlib import Path

import pytest
from pydantic import ValidationError

from gateway.config import ModelsConfig, Settings, load_app_config
from gateway.core.ssrf import UnsafeURLError, validate_base_url

CONFIG_DIR = Path(__file__).resolve().parents[2] / "configs"


def test_repo_config_loads() -> None:
    cfg = load_app_config(CONFIG_DIR)
    assert "chat-default" in cfg.models.aliases
    assert cfg.models.pricing_verified is False
    assert cfg.guardrails.policy("missing").fail_mode == "closed"


def test_every_alias_target_has_price() -> None:
    cfg = load_app_config(CONFIG_DIR)
    for alias in cfg.models.aliases.values():
        for t in alias.targets:
            assert cfg.models.price_for(t.provider, t.model).input_per_mtok >= 0


def test_live_alias_detection() -> None:
    cfg = load_app_config(CONFIG_DIR)
    assert cfg.models.is_live_alias("claude")
    assert not cfg.models.is_live_alias("chat-default")


def test_unknown_provider_rejected() -> None:
    with pytest.raises(ValidationError):
        ModelsConfig.model_validate(
            {
                "allowed_base_urls": [],
                "providers": {},
                "aliases": {"a": {"targets": [{"provider": "nope", "model": "m"}]}},
                "prices": {},
            }
        )


def test_base_url_off_allowlist_rejected() -> None:
    with pytest.raises(ValidationError):
        ModelsConfig.model_validate(
            {
                "allowed_base_urls": ["https://api.anthropic.com"],
                "providers": {"x": {"type": "anthropic", "base_url": "http://169.254.169.254"}},
                "aliases": {},
                "prices": {},
            }
        )


def test_short_jwt_secret_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(jwt_secret="short")  # type: ignore[arg-type]


def test_ssrf_allows_exact_match() -> None:
    assert validate_base_url("https://api.anthropic.com", ["https://api.anthropic.com"])
    assert validate_base_url("https://api.openai.com/v1/", ["https://api.openai.com/v1"])


def test_ssrf_rejects_lookalike() -> None:
    with pytest.raises(UnsafeURLError):
        validate_base_url("https://api.anthropic.com.evil.test", ["https://api.anthropic.com"])
