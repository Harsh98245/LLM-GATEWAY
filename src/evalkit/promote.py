"""Promote reviewed production candidates into a golden dataset.

Input is the JSONL exported by ``GET /v1/admin/candidates/export`` (approved candidates,
already redacted by the gateway). Each row is checked again before it is added:

* it needs a non-empty ``expected`` (the reviewer's correct answer),
* it must contain no personal data (the gateway's detector runs over the whole row),
* it must not duplicate an input already in the destination (normalised text hash).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from evalkit.datasets import Example, load_dataset, write_dataset
from gateway.guardrails.pii import detect_pii


def input_key(inp: dict[str, Any]) -> str:
    """Hash of the normalised input (case and whitespace folded) for de-duplication."""
    text = json.dumps(inp, sort_keys=True, ensure_ascii=False).lower()
    return hashlib.sha256(" ".join(text.split()).encode()).hexdigest()


def promote_candidates(
    source: Path, dest: Path, ids: list[str] | None = None, *, dry_run: bool = False
) -> dict[str, Any]:
    """Append eligible candidates to ``dest``. Returns counts and the reasons for skips."""
    candidates = load_dataset(source)
    existing = load_dataset(dest) if dest.exists() else []
    seen = {input_key(e.input) for e in existing}
    wanted = set(ids) if ids else None
    added: list[Example] = []
    skipped: dict[str, str] = {}
    for c in candidates:
        if wanted is not None and c.id not in wanted:
            continue
        if not c.expected:
            skipped[c.id] = "no expected answer (not reviewed)"
            continue
        if detect_pii(json.dumps({"input": c.input, "expected": c.expected}, ensure_ascii=False)):
            skipped[c.id] = "contains personal data"
            continue
        key = input_key(c.input)
        if key in seen:
            skipped[c.id] = "duplicate input"
            continue
        seen.add(key)
        added.append(Example(c.id, c.input, c.expected, {**c.meta, "promoted": True}))
    if added and not dry_run:
        write_dataset(dest, existing + added)
    return {
        "source": str(source),
        "dest": str(dest),
        "added": [e.id for e in added],
        "skipped": skipped,
        "dry_run": dry_run,
        "dest_size": len(existing) + (0 if dry_run else len(added)),
    }
