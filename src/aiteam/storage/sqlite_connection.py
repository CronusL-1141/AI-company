"""AI Team OS - How a SQLite connection ends when the call running on it is cancelled.

SQLAlchemy discards such a connection, but every step of that waits for the connection's
thread, and the thread is busy with the cancelled statement: until it is done or, for a
write, until another writer lets go of the lock. A second cancel (anyio cancels again at
every await) breaks off the wait before the pool has taken its slot back. The
connections opened here notice the cancel themselves: they interrupt the statement and
close on their own thread, and nobody waits for that.

Closing needs help too. ``sqlite3.Connection.close()`` leaves the connection open,
transaction and write lock included, while one of its statements is unfinished. A
statement that returns rows is unfinished until they are read, and the cursor of a
cancelled one lives on in the traceback of the CancelledError, a reference cycle, until
the garbage collector runs.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
import weakref
from collections.abc import Callable
from functools import partial
from typing import Any

import aiosqlite
from sqlalchemy.engine import Dialect

from aiteam.storage.lock_hold import WriteLockHold

logger = logging.getLogger(__name__)


class _Connection(sqlite3.Connection):
    """A connection whose close() ends its transaction, whoever still holds a cursor."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._cursors: weakref.WeakSet[sqlite3.Cursor] = weakref.WeakSet()

    def cursor(self, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
        cursor = super().cursor(*args, **kwargs)
        self._cursors.add(cursor)
        return cursor

    def close(self) -> None:
        cursors, self._cursors = self._cursors, weakref.WeakSet()
        for cursor in cursors:
            cursor.close()
        super().close()


class _Driver(aiosqlite.Connection):
    """An aiosqlite connection that stops when one of its calls is cancelled."""

    _stopped = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._hold = WriteLockHold()

    def stop(self) -> asyncio.Future | None:
        if self._stopped:  # the thread ends at the first stop; a later one would never be answered
            return None
        self._stopped = True
        return super().stop()

    async def _execute(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Every call to the connection's thread goes through here."""
        try:
            return await super()._execute(self._call, fn, *args, **kwargs)
        except asyncio.CancelledError:
            # A COMMIT runs to its end, so a write that got that far is kept. A cursor's
            # close does too: SQLAlchemy goes on using the connection after that one.
            if not self._stopped and fn.__name__ not in ("commit", "close"):
                await self.interrupt()
                self.stop()
            raise

    def _call(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """On the connection's thread: run ``fn``, and close if stop() was called meanwhile.

        stop() has queued a close as well, but a thread whose event loop is gone ends when
        it reports the result of ``fn``, which may just have got the write lock: waiting
        for that is the one thing SQLite does not interrupt.
        """
        began = time.monotonic()
        try:
            return fn(*args, **kwargs)
        finally:
            if self._stopped and self._connection is not None:
                self._connection.close()
            self._hold.ran(_statement(fn, args), time.monotonic() - began, in_transaction=self._in_transaction())

    def _in_transaction(self) -> bool:
        try:
            return self._connection is not None and self._connection.in_transaction
        except sqlite3.ProgrammingError:  # closed
            return False


def _statement(fn: Callable[..., Any], args: tuple[Any, ...]) -> str | None:
    """What a call to the connection's thread runs; None for one that reads on or closes."""
    if args and isinstance(args[0], str):
        return args[0]
    return {"commit": "COMMIT", "rollback": "ROLLBACK"}.get(getattr(fn, "__name__", ""))


def _open(database: str, **options: Any) -> _Driver:
    driver = _Driver(partial(sqlite3.connect, database, factory=_Connection, **options), iter_chunk_size=64)
    driver._thread.daemon = True  # noqa: SLF001 - as SQLAlchemy does for the connections it opens itself
    return driver


def adopt(dialect: Dialect) -> None:
    """Have the engine of ``dialect`` open its connections here, and discard them without waiting."""
    if not hasattr(aiosqlite.Connection, "stop"):
        # Below the declared version: the code was updated, pip did not get through. Work as
        # before rather than not at all.
        logger.warning("aiosqlite %s is too old: a cancelled write can keep the database locked. "
                       "Run install.py --update again.", aiosqlite.__version__)
        return
    dialect.connect = partial(dialect.connect, async_creator_fn=_open)
    dialect.do_terminate = lambda adapted: adapted.driver_connection.stop()
