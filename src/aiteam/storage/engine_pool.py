"""AI Team OS — Multi-DB engine pool.

Manages multiple SQLAlchemy async engines keyed by database URL,
enabling per-project database isolation with LRU eviction.
"""

from __future__ import annotations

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

from aiteam.storage import compressed_columns, sqlite_connection, table_writes
from aiteam.surrogates import json_dumps

logger = logging.getLogger(__name__)


# SQLite's page cache is bounded for the whole process, not per connection: a
# per-connection 20,000 pages (about 78 MB) times a pool of 30 connections was what
# the API's peak memory came to. The soft heap limit is process-wide
# (sqlite3_soft_heap_limit64): past it SQLite recycles cached pages instead of
# taking more memory, whichever connection asks. Each connection may use all of it.
PAGE_CACHE_BUDGET_KIB = 128 * 1024


def _prepare_sqlite_connection(dbapi_conn: Any, _connection_record: Any, *, readonly: bool = False) -> None:
    """Set the pragmas every new SQLite connection runs with, and add the functions its statements call."""
    cursor = dbapi_conn.cursor()
    # A merged database can use a rollback journal. Asking to change that is
    # itself a write, even when the caller just wants to list or export usage.
    if not readonly:
        cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA busy_timeout=30000")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute(f"PRAGMA soft_heap_limit={PAGE_CACHE_BUDGET_KIB * 1024}")
    cursor.execute(f"PRAGMA cache_size=-{PAGE_CACHE_BUDGET_KIB}")
    cursor.close()
    compressed_columns.register(dbapi_conn)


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
            sqlite_connection.adopt(engine.dialect)
            table_writes.observe(engine.sync_engine)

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
            self._factories[db_url] = async_sessionmaker(
                engine, expire_on_commit=False, sync_session_class=table_writes.TrackedSession)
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
