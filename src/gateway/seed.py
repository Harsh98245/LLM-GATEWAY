"""Idempotent seeding: teams from teams.yaml, bootstrap API keys, and prompts from prompts/."""

from __future__ import annotations

import asyncio
import logging

from sqlalchemy import select

from gateway.config import AppConfig, Settings, get_settings, load_app_config
from gateway.core.keys import hash_api_key, key_prefix
from gateway.db.models import ApiKey, Team
from gateway.db.session import Database

logger = logging.getLogger("gateway.seed")


def parse_bootstrap_keys(raw: str) -> dict[str, str]:
    """Parse ``team=key;team=key`` into a dict. Malformed entries are skipped with a warning."""
    out: dict[str, str] = {}
    for part in raw.split(";"):
        part = part.strip()
        if not part:
            continue
        team, sep, key = part.partition("=")
        if not sep or key_prefix(key.strip()) is None:
            logger.warning("skipping malformed bootstrap key entry for team %r", team.strip())
            continue
        out[team.strip()] = key.strip()
    return out


async def seed_teams(db: Database, config: AppConfig) -> int:
    """Create teams from config that do not exist yet. Existing teams are left unchanged."""
    created = 0
    async with db.session() as s:
        existing = set((await s.execute(select(Team.name))).scalars().all())
        for tc in config.teams.teams:
            if tc.name in existing:
                continue
            s.add(Team(**tc.model_dump()))
            created += 1
        await s.commit()
    return created


async def seed_bootstrap_keys(db: Database, raw: str) -> int:
    """Register bootstrap keys (by hash) for their teams if not already present."""
    created = 0
    keys = parse_bootstrap_keys(raw)
    async with db.session() as s:
        for team_name, key in keys.items():
            team = (
                await s.execute(select(Team).where(Team.name == team_name))
            ).scalar_one_or_none()
            if team is None:
                logger.warning("bootstrap key for unknown team %s ignored", team_name)
                continue
            prefix = key_prefix(key)
            assert prefix is not None
            if (
                await s.execute(select(ApiKey).where(ApiKey.prefix == prefix))
            ).scalar_one_or_none():
                continue
            s.add(
                ApiKey(
                    team_id=team.id,
                    name="bootstrap",
                    prefix=prefix,
                    key_hash=hash_api_key(key),
                    scopes=list(team.scopes),
                )
            )
            created += 1
        await s.commit()
    return created


async def seed_all(db: Database, settings: Settings, config: AppConfig) -> dict[str, int]:
    """Run every seeding step and return counts of created rows."""
    from gateway.prompts.registry import sync_prompts_from_dir

    teams = await seed_teams(db, config)
    keys = await seed_bootstrap_keys(db, settings.bootstrap_keys.get_secret_value())
    prompts = await sync_prompts_from_dir(db, settings.prompts_dir)
    return {"teams": teams, "keys": keys, "prompts": prompts}


def main() -> None:
    """CLI entry point (``gateway-seed`` / ``python -m gateway.seed``)."""
    logging.basicConfig(level=logging.INFO)
    settings = get_settings()

    async def _run() -> None:
        db = Database(settings.database_url)
        try:
            counts = await seed_all(db, settings, load_app_config(settings.config_dir))
            logger.info("seed complete: %s", counts)
        finally:
            await db.dispose()

    asyncio.run(_run())


if __name__ == "__main__":
    main()
