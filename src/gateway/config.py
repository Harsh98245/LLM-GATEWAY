"""Runtime settings (environment variables) and YAML configuration (configs/)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from gateway.core.ssrf import validate_base_url

Action = Literal["block", "redact", "flag", "allow"]


class Settings(BaseSettings):
    """Process settings read from GATEWAY_* environment variables or .env."""

    model_config = SettingsConfigDict(env_prefix="GATEWAY_", env_file=".env", extra="ignore")

    env: Literal["dev", "test", "prod"] = "dev"
    database_url: str = "sqlite+aiosqlite:///./.local/gateway.db"
    redis_url: str = "redis://localhost:6379/0"
    jwt_secret: SecretStr = SecretStr("dev-insecure-jwt-secret-change-me-0000000000")
    jwt_ttl_seconds: int = 900
    jwt_issuer: str = "llm-gateway"
    jwt_audience: str = "llm-gateway-api"
    config_dir: Path = Path("configs")
    prompts_dir: Path = Path("prompts")
    bootstrap_keys: SecretStr = SecretStr("")
    enable_live_providers: bool = False
    enable_fault_injection: bool = False
    max_request_bytes: int = 256 * 1024
    max_messages: int = 64
    trace_sample_rate: float = Field(default=0.1, ge=0.0, le=1.0)
    trace_payload_ttl_seconds: int = 86400
    cache_ttl_seconds: int = 3600
    idempotency_ttl_seconds: int = 86400
    otel_exporter_endpoint: str | None = None
    otel_sample_rate: float = Field(default=1.0, ge=0.0, le=1.0)
    metrics_token: SecretStr | None = Field(
        default=None, description="If set, GET /metrics needs 'Authorization: Bearer <token>'."
    )
    log_level: str = "INFO"
    log_json: bool = True
    fake_latency_ms: int | None = None
    fake_error_rate: float | None = None
    auto_setup: bool = Field(
        default=False,
        description="Create tables and seed at startup (tests, offline evals, local SQLite).",
    )

    @model_validator(mode="after")
    def _check_prod_secret(self) -> Settings:
        if self.env == "prod" and "insecure" in self.jwt_secret.get_secret_value():
            raise ValueError("GATEWAY_JWT_SECRET must be set in prod")
        if len(self.jwt_secret.get_secret_value()) < 32:
            raise ValueError("GATEWAY_JWT_SECRET must be at least 32 characters")
        return self


class ProviderConfig(BaseModel):
    """One provider endpoint (fake, anthropic or openai_compat)."""

    type: Literal["fake", "anthropic", "openai_compat"]
    base_url: str | None = None
    api_key_env: str | None = None
    live: bool = False
    timeout_s: float = 30.0
    latency_ms: int = 0
    jitter_ms: int = 0
    error_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    seed: int = 0


class Target(BaseModel):
    """A concrete provider + model that an alias can route to."""

    provider: str
    model: str


class AliasConfig(BaseModel):
    """A public model alias with an ordered fallback chain."""

    kind: Literal["chat", "embedding"] = "chat"
    description: str = ""
    targets: list[Target]
    deprecated: bool = False
    sunset: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)


class Price(BaseModel):
    """USD per one million tokens."""

    input_per_mtok: float
    output_per_mtok: float


class ModelsConfig(BaseModel):
    """Contents of configs/models.yaml."""

    pricing_verified: bool = False
    pricing_note: str = ""
    allowed_base_urls: list[str]
    providers: dict[str, ProviderConfig]
    aliases: dict[str, AliasConfig]
    prices: dict[str, Price]

    @model_validator(mode="after")
    def _check_references(self) -> ModelsConfig:
        for name, prov in self.providers.items():
            if prov.type != "fake":
                if not prov.base_url:
                    raise ValueError(f"provider {name} needs base_url")
                validate_base_url(prov.base_url, self.allowed_base_urls)
        for alias, cfg in self.aliases.items():
            if not cfg.targets:
                raise ValueError(f"alias {alias} has no targets")
            for t in cfg.targets:
                if t.provider not in self.providers:
                    raise ValueError(f"alias {alias} references unknown provider {t.provider}")
                if f"{t.provider}/{t.model}" not in self.prices:
                    raise ValueError(f"no price for {t.provider}/{t.model} (alias {alias})")
        return self

    def price_for(self, provider: str, model: str) -> Price:
        """Return the price entry for a provider/model pair."""
        return self.prices[f"{provider}/{model}"]

    def is_live_alias(self, alias: str) -> bool:
        """True if any target of the alias uses a live (billed) provider."""
        cfg = self.aliases[alias]
        return any(self.providers[t.provider].live for t in cfg.targets)


class TeamConfig(BaseModel):
    """A team definition from configs/teams.yaml."""

    name: str
    description: str = ""
    scopes: list[Literal["chat", "embed", "eval", "admin"]]
    rpm: int = 60
    tokens_per_day: int = 100_000
    spend_per_day_usd: float = 1.0
    allowed_aliases: list[str] = Field(default_factory=lambda: ["*"])
    allow_live: bool = False
    guardrail_policy: str = "default"


class TeamsConfig(BaseModel):
    """Contents of configs/teams.yaml."""

    teams: list[TeamConfig]


class PiiInputConfig(BaseModel):
    """Personal-data detection on input."""

    enabled: bool = True
    action: Action = "redact"
    entities: list[str] = Field(
        default_factory=lambda: ["email", "phone", "credit_card", "sin", "account_number"]
    )
    use_presidio: bool = False


class InjectionConfig(BaseModel):
    """Prompt-injection detection on input."""

    enabled: bool = True
    action: Literal["block", "flag", "allow"] = "block"
    threshold: float = 0.5
    classifier_enabled: bool = False
    classifier_alias: str | None = None


class InputPolicy(BaseModel):
    """All input checks for one policy."""

    pii: PiiInputConfig = Field(default_factory=PiiInputConfig)
    injection: InjectionConfig = Field(default_factory=InjectionConfig)


class OutputPolicy(BaseModel):
    """All output checks for one policy."""

    pii_leak_action: Action = "redact"
    prompt_leak_action: Literal["block", "flag", "allow"] = Field(
        default="block",
        description="What to do if the reply repeats a line of the system prompt verbatim.",
    )
    max_output_chars: int = 8000
    enforce_json_schema: bool = True


class GuardrailPolicy(BaseModel):
    """A named guardrail policy."""

    fail_mode: Literal["open", "closed"] = "closed"
    input: InputPolicy = Field(default_factory=InputPolicy)
    output: OutputPolicy = Field(default_factory=OutputPolicy)


class GuardrailsConfig(BaseModel):
    """Contents of configs/guardrails.yaml."""

    default_policy: str = "default"
    policies: dict[str, GuardrailPolicy]

    def policy(self, name: str | None) -> GuardrailPolicy:
        """Return the named policy, falling back to the default policy."""
        return self.policies.get(name or "", self.policies[self.default_policy])


class AppConfig(BaseModel):
    """All YAML configuration in one object."""

    models: ModelsConfig
    teams: TeamsConfig
    guardrails: GuardrailsConfig

    @model_validator(mode="after")
    def _check_teams(self) -> AppConfig:
        for team in self.teams.teams:
            if team.guardrail_policy not in self.guardrails.policies:
                raise ValueError(f"team {team.name} uses unknown policy {team.guardrail_policy}")
            for alias in team.allowed_aliases:
                if alias != "*" and alias not in self.models.aliases:
                    raise ValueError(f"team {team.name} allows unknown alias {alias}")
        return self


def _read_yaml(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a mapping")
    return data


def load_app_config(config_dir: Path) -> AppConfig:
    """Load and validate models.yaml, teams.yaml and guardrails.yaml from a directory."""
    return AppConfig(
        models=ModelsConfig.model_validate(_read_yaml(config_dir / "models.yaml")),
        teams=TeamsConfig.model_validate(_read_yaml(config_dir / "teams.yaml")),
        guardrails=GuardrailsConfig.model_validate(_read_yaml(config_dir / "guardrails.yaml")),
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide Settings (cached)."""
    return Settings()
