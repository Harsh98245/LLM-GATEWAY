"""Prompt registry (filled in at milestone M5)."""

from __future__ import annotations

from pathlib import Path

from gateway.db.session import Database


async def sync_prompts_from_dir(db: Database, prompts_dir: Path) -> int:
    """Load prompt YAML files into the database. Placeholder until M5."""
    return 0
