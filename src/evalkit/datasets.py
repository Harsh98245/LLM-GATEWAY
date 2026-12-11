"""JSONL datasets: one example per line with ``id``, ``input`` and ``expected``."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class DatasetError(ValueError):
    """The dataset file is malformed."""


@dataclass
class Example:
    """One evaluation example."""

    id: str
    input: dict[str, Any]
    expected: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)


def file_sha256(path: Path) -> str:
    """sha256 of the file bytes (recorded in every run manifest)."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_dataset(path: Path, limit: int | None = None) -> list[Example]:
    """Load and validate a JSONL dataset (unique ids, object ``input``/``expected``)."""
    if not path.exists():
        raise DatasetError(f"dataset not found: {path}")
    examples: list[Example] = []
    seen: set[str] = set()
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise DatasetError(f"{path}:{lineno}: invalid JSON ({exc.msg})") from exc
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise DatasetError(f"{path}:{lineno}: each row needs a string 'id'")
        if not isinstance(row.get("input"), dict):
            raise DatasetError(f"{path}:{lineno}: 'input' must be an object")
        if not isinstance(row.get("expected", {}), dict):
            raise DatasetError(f"{path}:{lineno}: 'expected' must be an object")
        if row["id"] in seen:
            raise DatasetError(f"{path}:{lineno}: duplicate id {row['id']}")
        seen.add(row["id"])
        examples.append(
            Example(row["id"], row["input"], row.get("expected", {}), row.get("meta", {}))
        )
    if limit is not None:
        examples = examples[:limit]
    return examples


def write_dataset(path: Path, examples: list[Example]) -> None:
    """Write examples as JSONL (LF line endings, UTF-8)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as f:
        for ex in examples:
            row: dict[str, Any] = {"id": ex.id, "input": ex.input, "expected": ex.expected}
            if ex.meta:
                row["meta"] = ex.meta
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
