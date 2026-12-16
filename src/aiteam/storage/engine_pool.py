"""AI Team OS — Multi-DB engine pool.

Manages multiple SQLAlchemy async engines keyed by database URL,
enabling per-project database isolation with LRU eviction.
"""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from functools import partial
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from aiteam.surrogates import json_dumps

logger = logging.getLogger(__name__)


def _answer_every_stop(connection: Any) -> None:
    """Give every stop() of an aiosqlite connection the first stop()'s answer.

    stop() queues an end marker for the connection's worker thread and returns a
    future the thread resolves on reaching it. The thread ends there, so the marker
    of a later stop() is never reached and its future never resolved. SQLAlchemy
    stops a connection twice when a statement in flight is cancelled twice: the first
    cancel closes the connection behind the statement, and close() ends with a stop()
    it waits for; the second cancel stops the connection outright. That close() then
    waited forever, and so did asyncio.Runner.close() at the end of an in-process host
    (TestClient's portal, asyncio.run after Ctrl-C), which cancels the exit steps the
    lifespan left on a locked database (api/exit_writes) and waits for them.

    A later stop() returns the first one's future while it can be waited for here
    (pending, on the running loop): it resolves once the thread has ended.
    """
    stop = getattr(connection, "stop", None)
    if stop is None:  # aiosqlite before 0.22.1: no stop(), and SQLAlchemy calls none
        return
    stopped = False
    first: asyncio.Future | None = None

    def stop_once() -> asyncio.Future | None:
        nonlocal stopped, first
        if not stopped:
            stopped, first = True, stop()
            return first
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:  # garbage collection: nothing waits for the answer
            return None
        return first if first is not None and not first.done() and first.get_loop() is running else None

    connection.stop = stop_once


def _prepare_sqlite_connection(dbapi_conn: Any, _connection_record: Any, *, readonly: bool = False) -> None:
    """Set up every new SQLite connection: a stop() that is always answered, and the pragmas."""
    _answer_every_stop(dbapi_conn.driver_connection)
    cursor = dbapi_conn.cursor()
    # A merged database can use a rollback journal. Asking to change that is
    # itself a write, even when the caller just wants to list or export usage.
    if not readonly:
        cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA busy_timeout=30000")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA cache_size=20000")
    cursor.close()


class EnginePool:
    """Pool of SQLAlchemy async engines, keyed by database URL.

    Uses LRU eviction when the pool exceeds max_size.
    Each unique db_url gets its own engine and session factory.
    """

    def __init__(self, max_size: int = 20) -> None:
        self._engines: OrderedDict[str, AsyncEngine] = OrderedDict()
        self._factories: dict[str, async_sessionmaker[AsyncSession]] = {}
        self._max_size = max_size
        self._pending_dispose: list[AsyncEngine] = []

    def get_engine(self, db_url: str) -> AsyncEngine:
        """Get or create an engine for the given database URL.

        Args:
            db_url: SQLAlchemy database URL.

        Returns:
            AsyncEngine instance.
        """
        if db_url in self._engines:
            self._engines.move_to_end(db_url)
            return self._engines[db_url]

        # Evict oldest engine if pool is full
        if len(self._engines) >= self._max_size:
            oldest_url, oldest_engine = self._engines.popitem(last=False)
            self._factories.pop(oldest_url, None)
            self._pending_dispose.append(oldest_engine)
            logger.info("EnginePool: evicted engine for %s", oldest_url[:60])

        # Every JSON column is written through json_dumps: a lone surrogate becomes
        # U+FFFD here, whoever the writer is (request, hook, file ingest, migration).
        # Stored JSON is otherwise byte-identical to json.dumps.
        kwargs: dict[str, Any] = {"echo": False, "json_serializer": json_dumps}
        if "sqlite" in db_url:
            kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
        elif "postgresql" in db_url:
            kwargs["pool_size"] = 10
            kwargs["max_overflow"] = 20
            kwargs["pool_pre_ping"] = True
            kwargs["pool_recycle"] = 3600

        engine = create_async_engine(db_url, **kwargs)
        if "sqlite" in db_url:
            readonly = make_url(db_url).query.get("mode") == "ro"
            event.listens_for(engine.sync_engine, "connect")(partial(_prepare_sqlite_connection, readonly=readonly))

        self._engines[db_url] = engine
        return engine

    def get_session_factory(self, db_url: str) -> async_sessionmaker[AsyncSession]:
        """Get or create a session factory for the given database URL.

        Args:
            db_url: SQLAlchemy database URL.

        Returns:
            async_sessionmaker instance.
        """
        if db_url not in self._factories:
            engine = self.get_engine(db_url)
            self._factories[db_url] = async_sessionmaker(engine, expire_on_commit=False)
        return self._factories[db_url]

    async def dispose_all(self) -> None:
        """Dispose all engines and clear the pool."""
        # Dispose pending evicted engines
        for engine in self._pending_dispose:
            try:
                await engine.dispose()
            except Exception:
                pass
        self._pending_dispose.clear()

        # Dispose all active engines
        for engine in self._engines.values():
            try:
                await engine.dispose()
            except Exception:
                pass
        self._engines.clear()
        self._factories.clear()

    async def dispose_pending(self) -> None:
        """Dispose only evicted engines (call periodically to free resources)."""
        for engine in self._pending_dispose:
            try:
                await engine.dispose()
            except Exception:
                pass
        self._pending_dispose.clear()


# Global engine pool instance
engine_pool = EnginePool()
