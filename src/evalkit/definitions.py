"""Eval definitions: YAML files in evals/definitions/ that say what to run and how to gate."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFINITIONS_DIR = REPO_ROOT / "evals" / "definitions"

Task = Literal["triage", "summary", "rag", "injection", "judge_pointwise", "judge_pairwise"]


class TargetConfig(BaseModel):
    """What the eval calls through the gateway."""

    model_config = ConfigDict(extra="forbid")
    prompt: str | None = None
    model: str | None = None
    team: str = "support-app"
    embed_model: str = "embed-default"


class GateRule(BaseModel):
    """Thresholds for one metric. ``severity: warn`` reports but never fails the gate."""

    model_config = ConfigDict(extra="forbid")
    min: float | None = None
    max: float | None = None
    max_drop: float | None = Field(default=None, description="Allowed absolute drop vs baseline")
    max_increase: float | None = Field(default=None, description="Allowed absolute rise")
    max_increase_pct: float | None = Field(default=None, description="Allowed % rise vs baseline")
    severity: Literal["fail", "warn"] = "fail"


class EvalDefinition(BaseModel):
    """One eval: dataset, task, target, judge and gate."""

    model_config = ConfigDict(extra="forbid")
    name: str
    description: str
    task: Task
    dataset: str
    corpus: str | None = None
    target: TargetConfig = Field(default_factory=TargetConfig)
    judge_model: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    concurrency: int = Field(default=8, ge=1, le=64)
    gate: dict[str, GateRule] = Field(default_factory=dict)

    def dataset_path(self) -> Path:
        """Absolute dataset path."""
        return REPO_ROOT / self.dataset

    def corpus_path(self) -> Path | None:
        """Absolute corpus path (RAG only)."""
        return REPO_ROOT / self.corpus if self.corpus else None

    def fingerprint(self) -> str:
        """Short hash of the definition (recorded in run manifests)."""
        data = json.dumps(self.model_dump(mode="json"), sort_keys=True)
        return hashlib.sha256(data.encode()).hexdigest()[:12]


def definition_path(name_or_path: str) -> Path:
    """Resolve a definition name (``support-triage``) or a path to a YAML file."""
    path = Path(name_or_path)
    if path.suffix in (".yaml", ".yml") and path.exists():
        return path
    candidate = DEFINITIONS_DIR / f"{name_or_path}.yaml"
    if candidate.exists():
        return candidate
    raise FileNotFoundError(f"no eval definition named {name_or_path!r} in {DEFINITIONS_DIR}")


def load_definition(name_or_path: str) -> EvalDefinition:
    """Load and validate one definition."""
    raw = yaml.safe_load(definition_path(name_or_path).read_text(encoding="utf-8"))
    return EvalDefinition.model_validate(raw)


def list_definitions() -> list[EvalDefinition]:
    """All definitions, sorted by name."""
    return sorted(
        (load_definition(str(p)) for p in DEFINITIONS_DIR.glob("*.yaml")), key=lambda d: d.name
    )
