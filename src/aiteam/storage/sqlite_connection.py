"""AI Team OS - The SQLite connection every engine opens, and how an abandoned one ends.

SQLAlchemy discards the connection of a cancelled statement: it closes it from the
connection's worker thread. That alone gave neither the write lock nor the pool slot
back until the garbage collector ran:

* ``sqlite3.Connection.close()`` is ``sqlite3_close_v2``, which keeps the connection
  and its transaction open while a statement is unfinished. A statement that returns
  rows is unfinished until they are read, and after a cancel its cursor lives on in the
  traceback of the CancelledError, a reference cycle. ``Connection.close()`` here
  finishes the cursors and the transaction first.
* SQLAlchemy waits for that close, and a cancelled anyio scope (Starlette, MCP) cancels
  the wait as well, before the pool has taken its slot back. ``end_connection`` hands
  the close to the worker thread, where nothing can cancel it.

A cancelled transaction is rolled back as a whole, unless its COMMIT had been handed to
the connection: that one runs to its end, and the write stays although its caller sees
the cancellation.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import weakref
from typing import Any

import anyio
from sqlalchemy.util.concurrency import await_only, in_greenlet

# The longest a cancelled call waits for its connection to be closed. An interrupted
# statement ends within milliseconds; what can outlast this is a wait for another
# writer's lock, which SQLite does not let anyone interrupt, or a COMMIT. Either goes on
# without the caller, and the connection is closed right after it. Kept well under
# EXIT_WRITE_BUDGET_SECONDS, so a loop stopped at exit is done inside that budget.
CANCEL_WAIT_SECONDS = 0.5


class Connection(sqlite3.Connection):
    """A connection whose close() ends its transaction, whoever still holds a cursor.

    Used from one thread, its worker's, except for ``abandon``.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._cursors: weakref.WeakSet[sqlite3.Cursor] = weakref.WeakSet()
        self._closed = False
        self._abandoned = False
        self._committing = False
        # Held to change what ``abandon`` looks at, so that looking and interrupting are one step.
        self._state = threading.Lock()

    def cursor(self, factory: type[sqlite3.Cursor] | None = None) -> sqlite3.Cursor:
        cursor = super().cursor(factory or _Cursor)
        self._cursors.add(cursor)
        return cursor

    def commit(self) -> None:
        with self._state:
            self._committing = True
        try:
            super().commit()
        finally:
            self._committing = False

    def close(self) -> None:
        with self._state:
            if self._closed:
                return
            self._closed = True
        try:
            # The rollback frees the write lock, the cursors the read snapshot that
            # would otherwise keep the WAL from being reset.
            for cursor in list(self._cursors):
                cursor.close()
            if self.in_transaction:
                self.rollback()
        finally:
            super().close()

    def abandon(self) -> None:
        """Have the connection close once its running statement returns, and make that soon:
        the statement is interrupted, unless it is a COMMIT. From any thread."""
        with self._state:
            self._abandoned = True
            if not self._committing and not self._closed:
                self.interrupt()

    def close_if_abandoned(self) -> None:
        if self._abandoned:
            self.close()


class _Cursor(sqlite3.Cursor):
    """Closes an abandoned connection as soon as its statement returns.

    The close queued on the worker thread comes next anyway, unless the event loop is
    gone by then: reporting the statement's result fails and ends the thread, while a
    statement that was waiting for the write lock has just got it.
    """

    def execute(self, *args: Any) -> sqlite3.Cursor:
        try:
            return super().execute(*args)
        finally:
            self.connection.close_if_abandoned()

    def executemany(self, *args: Any) -> sqlite3.Cursor:
        try:
            return super().executemany(*args)
        finally:
            self.connection.close_if_abandoned()


def end_connection(adapted: Any) -> None:
    """Close a connection nobody will use again; the dialect's ``do_terminate``.

    Interrupts its statement and leaves the closing to its worker thread, whatever
    happens to the caller. Waits at most CANCEL_WAIT_SECONDS for that.
    """
    driver = adapted.driver_connection
    connection = driver._connection  # noqa: SLF001 - aiosqlite's interrupt() is a coroutine
    if connection is None:  # closed already, its thread with it
        return
    connection.abandon()
    if not hasattr(driver, "stop"):  # aiosqlite before 0.22.1: SQLAlchemy's own close has to do
        adapted.terminate()
        return
    stopped = driver.stop()
    if stopped is not None and in_greenlet():  # else collected as garbage: nobody waits
        await_only(_wait_until(stopped))


async def _wait_until(stopped: asyncio.Future) -> None:
    try:
        with anyio.move_on_after(CANCEL_WAIT_SECONDS, shield=True):
            await stopped
    except asyncio.CancelledError:
        pass  # a second cancel of the same task: the first is already on its way out
