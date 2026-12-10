"""Prompt registry: versioned prompts in the database, seeded from prompts/*.yaml.

Rules:
* versions are semantic (MAJOR.MINOR.PATCH) and unique per prompt name
* status moves draft -> active -> deprecated; active and deprecated versions are immutable
* callers reference ``name@version`` or just ``name`` (resolved through rollout weights,
  else the highest active version)
* drafts can only be called explicitly, and only with the ``eval`` scope
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select

from gateway.core.audit import record_audit
from gateway.db.models import PromptVersion, RolloutRule
from gateway.db.session import Database
from gateway.prompts.render import check_template
from gateway.prompts.rollout import choose_version, validate_weights

logger = logging.getLogger("gateway.prompts")
SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,99}$")
Status = Literal["draft", "active", "deprecated"]
ROLLOUT_CACHE_SECONDS = 10.0


class PromptError(Exception):
    """A registry rule was broken. ``code`` maps to an HTTP status in the API layer."""

    def __init__(self, code: int, slug: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.slug = slug


class PromptMessage(BaseModel):
    """A template message."""

    role: Literal["system", "user", "assistant"]
    content: str = Field(max_length=20_000)


class PromptSpec(BaseModel):
    """The content of one prompt version (what YAML files and the admin API carry)."""

    name: str
    version: str
    messages: list[PromptMessage] = Field(min_length=1, max_length=20)
    variables_schema: dict[str, Any] = Field(default_factory=lambda: {"type": "object"})
    response_schema: dict[str, Any] | None = None
    default_model: str | None = None
    author: str = Field(default="unknown", max_length=100)
    change_note: str = Field(default="", max_length=2000)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not NAME.match(v):
            raise ValueError("name must be lowercase letters, digits, '-' or '_'")
        return v

    @field_validator("version")
    @classmethod
    def _version(cls, v: str) -> str:
        parse_version(v)
        return v

    @field_validator("messages")
    @classmethod
    def _templates_compile(cls, v: list[PromptMessage]) -> list[PromptMessage]:
        for m in v:
            check_template(m.content)
        return v

    def content_hash(self) -> str:
        """Hash of everything that affects model behaviour (not author or note)."""
        payload = {
            "messages": [m.model_dump() for m in self.messages],
            "variables_schema": self.variables_schema,
            "response_schema": self.response_schema,
            "default_model": self.default_model,
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def parse_version(version: str) -> tuple[int, int, int]:
    """'1.2.3' -> (1, 2, 3); raises ValueError for anything that is not strict semver."""
    m = SEMVER.match(version)
    if not m:
        raise ValueError(f"not a semantic version: {version!r}")
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def parse_ref(ref: str) -> tuple[str, str | None]:
    """'support-triage@1.1.0' -> ('support-triage', '1.1.0'); 'support-triage' -> (.., None)."""
    name, _, version = ref.partition("@")
    return name, version or None


def spec_from_row(row: PromptVersion) -> PromptSpec:
    """Build a PromptSpec from a database row."""
    return PromptSpec(
        name=row.name,
        version=row.version,
        messages=[PromptMessage(**m) for m in row.messages],
        variables_schema=row.variables_schema,
        response_schema=row.response_schema,
        default_model=row.default_model,
        author=row.author,
        change_note=row.change_note,
    )


class PromptRegistry:
    """Reads and changes prompt versions; caches immutable versions in memory."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self._immutable: dict[tuple[str, str], PromptVersion] = {}
        self._rollouts: dict[str, tuple[dict[str, int] | None, float]] = {}

    async def get(self, name: str, version: str) -> PromptVersion:
        """Return one version or raise PromptError(404)."""
        key = (name, version)
        if key in self._immutable:
            return self._immutable[key]
        async with self.db.session() as s:
            row = (
                await s.execute(
                    select(PromptVersion).where(
                        PromptVersion.name == name, PromptVersion.version == version
                    )
                )
            ).scalar_one_or_none()
        if row is None:
            raise PromptError(404, "prompt-not-found", f"prompt {name}@{version} not found")
        if row.status == "active":
            self._immutable[key] = row
        return row

    async def list_versions(self, name: str | None = None) -> list[PromptVersion]:
        """All versions (optionally of one prompt), ordered by name and semver."""
        stmt = select(PromptVersion)
        if name:
            stmt = stmt.where(PromptVersion.name == name)
        async with self.db.session() as s:
            rows = list((await s.execute(stmt)).scalars().all())
        return sorted(rows, key=lambda r: (r.name, r.major, r.minor, r.patch))

    async def get_rollout(self, name: str) -> dict[str, int] | None:
        """Rollout weights for a prompt (cached briefly)."""
        cached = self._rollouts.get(name)
        if cached and time.monotonic() - cached[1] < ROLLOUT_CACHE_SECONDS:
            return cached[0]
        async with self.db.session() as s:
            rule = await s.get(RolloutRule, name)
        weights = {k: int(v) for k, v in rule.weights.items()} if rule else None
        self._rollouts[name] = (weights, time.monotonic())
        return weights

    async def resolve(
        self, ref: str, *, sticky_key: str, allow_draft: bool
    ) -> tuple[PromptVersion, list[str]]:
        """Turn a reference into a concrete version. Returns (row, warnings)."""
        name, version = parse_ref(ref)
        warnings: list[str] = []
        if version is None:
            weights = await self.get_rollout(name)
            if weights:
                version = choose_version(name, weights, sticky_key)
            else:
                active = [r for r in await self.list_versions(name) if r.status == "active"]
                if not active:
                    raise PromptError(404, "prompt-not-found", f"no active version of {name}")
                version = active[-1].version
        row = await self.get(name, version)
        if row.status == "draft" and not allow_draft:
            raise PromptError(
                403, "draft-prompt", f"{name}@{version} is a draft; drafts need the eval scope"
            )
        if row.status == "deprecated":
            warnings.append(f"prompt {name}@{version} is deprecated")
        return row, warnings

    async def create_draft(self, spec: PromptSpec, actor: str) -> PromptVersion:
        """Add a new draft version."""
        major, minor, patch = parse_version(spec.version)
        async with self.db.session() as s:
            exists = (
                await s.execute(
                    select(PromptVersion.id).where(
                        PromptVersion.name == spec.name, PromptVersion.version == spec.version
                    )
                )
            ).first()
            if exists:
                raise PromptError(409, "conflict", f"{spec.name}@{spec.version} already exists")
            row = _row_from_spec(spec, "draft", major, minor, patch)
            s.add(row)
            record_audit(
                s,
                actor,
                "prompt.create",
                f"{spec.name}@{spec.version}",
                {"content_hash": row.content_hash, "change_note": spec.change_note},
            )
            await s.commit()
        return row

    async def update_draft(self, spec: PromptSpec, actor: str) -> PromptVersion:
        """Replace the content of a draft. Active and deprecated versions cannot change."""
        async with self.db.session() as s:
            row = (
                await s.execute(
                    select(PromptVersion).where(
                        PromptVersion.name == spec.name, PromptVersion.version == spec.version
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                raise PromptError(404, "prompt-not-found", f"{spec.name}@{spec.version} not found")
            if row.status != "draft":
                raise PromptError(
                    409,
                    "immutable-prompt",
                    f"{spec.name}@{spec.version} is {row.status}; create a new version",
                )
            row.messages = [m.model_dump() for m in spec.messages]
            row.variables_schema = spec.variables_schema
            row.response_schema = spec.response_schema
            row.default_model = spec.default_model
            row.change_note = spec.change_note
            row.content_hash = spec.content_hash()
            record_audit(
                s,
                actor,
                "prompt.update_draft",
                f"{spec.name}@{spec.version}",
                {"content_hash": row.content_hash},
            )
            await s.commit()
        return row

    async def set_status(
        self, name: str, version: str, status: Status, actor: str
    ) -> PromptVersion:
        """Activate a draft or deprecate an active version."""
        allowed = {("draft", "active"), ("active", "deprecated")}
        async with self.db.session() as s:
            row = (
                await s.execute(
                    select(PromptVersion).where(
                        PromptVersion.name == name, PromptVersion.version == version
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                raise PromptError(404, "prompt-not-found", f"{name}@{version} not found")
            if (row.status, status) not in allowed:
                raise PromptError(
                    409, "invalid-transition", f"cannot move {row.status} -> {status}"
                )
            if status == "deprecated":
                rule = await s.get(RolloutRule, name)
                if rule and int(rule.weights.get(version, 0)) > 0:
                    raise PromptError(
                        409, "in-rollout", "remove the version from the rollout first"
                    )
            row.status = status
            now = datetime.now(UTC)
            if status == "active":
                row.activated_at = now
            else:
                row.deprecated_at = now
            record_audit(
                s,
                actor,
                f"prompt.{status}",
                f"{name}@{version}",
                {"content_hash": row.content_hash},
            )
            await s.commit()
        self._immutable.pop((name, version), None)
        return row

    async def set_rollout(self, name: str, weights: dict[str, int], actor: str) -> dict[str, int]:
        """Set rollout weights; every version with weight > 0 must be active."""
        validate_weights(weights)
        for version, weight in weights.items():
            row = await self.get(name, version)
            if weight > 0 and row.status != "active":
                raise PromptError(409, "not-active", f"{name}@{version} is {row.status}")
        async with self.db.session() as s:
            rule = await s.get(RolloutRule, name)
            before = dict(rule.weights) if rule else None
            if rule is None:
                s.add(RolloutRule(name=name, weights=weights, updated_by=actor))
            else:
                rule.weights = weights
                rule.updated_by = actor
                rule.updated_at = datetime.now(UTC)
            record_audit(s, actor, "prompt.rollout", name, {"before": before, "after": weights})
            await s.commit()
        self._rollouts.pop(name, None)
        return weights


def _row_from_spec(
    spec: PromptSpec, status: str, major: int, minor: int, patch: int
) -> PromptVersion:
    return PromptVersion(
        name=spec.name,
        version=spec.version,
        major=major,
        minor=minor,
        patch=patch,
        messages=[m.model_dump() for m in spec.messages],
        variables_schema=spec.variables_schema,
        response_schema=spec.response_schema,
        default_model=spec.default_model,
        status=status,
        author=spec.author,
        change_note=spec.change_note,
        content_hash=spec.content_hash(),
        activated_at=datetime.now(UTC) if status == "active" else None,
    )


def load_prompt_files(prompts_dir: Path) -> list[tuple[PromptSpec, str, list[dict[str, Any]]]]:
    """Read every prompts/<name>/<version>.yaml. Returns (spec, status, examples) tuples."""
    out = []
    for path in sorted(prompts_dir.glob("*/*.yaml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        status = data.pop("status", "draft")
        examples = data.pop("examples", [])
        spec = PromptSpec.model_validate(data)
        if path.parent.name != spec.name or path.stem != spec.version:
            raise ValueError(f"{path}: file location does not match {spec.name}@{spec.version}")
        out.append((spec, status, examples))
    return out


async def sync_prompts_from_dir(db: Database, prompts_dir: Path) -> int:
    """Insert prompt versions from YAML that are not in the database yet.

    Drafts that changed on disk are updated. A changed active/deprecated version is NOT
    overwritten (it is immutable); a warning is logged so the author bumps the version.
    """
    if not prompts_dir.exists():
        return 0
    created = 0
    files = load_prompt_files(prompts_dir)
    async with db.session() as s:
        for spec, status, _examples in files:
            row = (
                await s.execute(
                    select(PromptVersion).where(
                        PromptVersion.name == spec.name, PromptVersion.version == spec.version
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                s.add(_row_from_spec(spec, status, *parse_version(spec.version)))
                record_audit(
                    s, "seed", "prompt.seed", f"{spec.name}@{spec.version}", {"status": status}
                )
                created += 1
            elif row.content_hash != spec.content_hash():
                if row.status == "draft":
                    row.messages = [m.model_dump() for m in spec.messages]
                    row.variables_schema = spec.variables_schema
                    row.response_schema = spec.response_schema
                    row.default_model = spec.default_model
                    row.content_hash = spec.content_hash()
                else:
                    logger.warning(
                        "%s@%s differs from the immutable %s version in the database; "
                        "bump the version instead of editing it",
                        spec.name,
                        spec.version,
                        row.status,
                    )
        await s.commit()
        rollout_file = prompts_dir / "rollouts.yaml"
        if rollout_file.exists():
            rollouts = yaml.safe_load(rollout_file.read_text(encoding="utf-8")) or {}
            for name, weights in rollouts.items():
                if await s.get(RolloutRule, name) is None:
                    clean = {str(k): int(v) for k, v in weights.items()}
                    validate_weights(clean)
                    s.add(RolloutRule(name=name, weights=clean, updated_by="seed"))
            await s.commit()
    return created
