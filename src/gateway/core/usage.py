"""Buffered background writer for request logs, guardrail events and trace candidates."""

from __future__ import annotations

import asyncio
import contextlib
import logging

from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from gateway.db.models import Base
from gateway.db.session import Database

logger = logging.getLogger("gateway.usage")


class UsageWriter:
    """Collects ORM rows and inserts them in batches, off the request path.

    Rows are flushed every ``interval_s`` seconds, when ``batch_size`` rows are waiting,
    and on shutdown. If the database is down, rows are logged and dropped (usage logs
    are best-effort; quota enforcement uses Redis and does not depend on them).
    """

    def __init__(self, db: Database, interval_s: float = 0.5, batch_size: int = 200) -> None:
        self.db = db
        self.interval_s = interval_s
        self.batch_size = batch_size
        self._rows: list[Base] = []
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self.dropped = 0

    def add(self, row: Base) -> None:
        """Queue a row for insertion."""
        self._rows.append(row)
        if len(self._rows) >= self.batch_size and self._task is not None:
            asyncio.get_running_loop().create_task(self.flush())

    async def flush(self) -> int:
        """Insert all queued rows now. Returns how many were written."""
        async with self._lock:
            rows, self._rows = self._rows, []
            if not rows:
                return 0
            try:
                async with self.db.session() as s:
                    s.add_all(rows)
                    await s.commit()
                return len(rows)
            except IntegrityError:
                return await self._insert_one_by_one(rows)
            except SQLAlchemyError:
                self.dropped += len(rows)
                logger.exception("usage flush failed; dropped %d rows", len(rows))
                return 0

    async def _insert_one_by_one(self, rows: list[Base]) -> int:
        written = 0
        for row in rows:
            try:
                async with self.db.session() as s:
                    await s.merge(row)
                    await s.commit()
                written += 1
            except SQLAlchemyError:
                self.dropped += 1
        return written

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.interval_s)
            await self.flush()

    def start(self) -> None:
        """Start the periodic flush task."""
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    async def aclose(self) -> None:
        """Stop the loop and flush what is left."""
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self.flush()
