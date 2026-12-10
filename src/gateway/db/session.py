"""Async database engine and session factory."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from gateway.db.models import Base


class Database:
    """Owns the async engine. Use ``db.session()`` as an async context manager."""

    def __init__(self, url: str) -> None:
        if url.startswith("sqlite"):
            path = url.split("///", 1)[-1]
            if path and path != ":memory:":
                Path(path).parent.mkdir(parents=True, exist_ok=True)
            self.engine = create_async_engine(url)
        else:
            self.engine = create_async_engine(
                url, pool_pre_ping=True, pool_size=10, max_overflow=20
            )
        self.sessionmaker = async_sessionmaker(self.engine, expire_on_commit=False)
        self.url = url

    def session(self) -> AsyncSession:
        """Open a new session (use with ``async with``)."""
        return self.sessionmaker()

    async def create_all(self) -> None:
        """Create tables directly from the models (tests and local SQLite only)."""
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    async def ping(self) -> bool:
        """Return True if the database answers a trivial query."""
        from sqlalchemy import text

        try:
            async with self.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    async def dispose(self) -> None:
        """Close all pooled connections."""
        await self.engine.dispose()
