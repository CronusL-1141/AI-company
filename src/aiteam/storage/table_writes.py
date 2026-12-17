"""Which tables this process has written, told once the writes are in the database.

What a page shows follows from rows, and rows are written in many places, some of which
announce nothing (a session's container team, a failure analysis, an agent's status).
Subscribers learn of every write made through ``get_session`` or ``unit_of_work``
(aiteam.storage.connection), so no writer has to remember to announce it.

Telling stays out of the write's way. A statement that ran notes its table; nothing here
runs while a transaction is rolled back, cancelled or on its way through COMMIT. Once the
commit call has returned and the connection is back in the pool, the subscriber's own
event loop is asked to call it: its trouble is never the writer's.

Not told: what another process writes, and the transactions on a bare connection, which
tests/unit/storage/test_table_writes.py lists.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from weakref import WeakKeyDictionary

from sqlalchemy import Connection, Engine, event
from sqlalchemy.orm import Session, SessionTransaction

logger = logging.getLogger(__name__)

Listener = Callable[[frozenset[str]], None]

_subscribers: list[tuple[asyncio.AbstractEventLoop, Listener]] = []

# When to tell of a commit whose caller was cancelled: it runs to its end on the
# connection's thread, unobserved. The last is past the longest a statement waits for a
# lock (PRAGMA busy_timeout, aiteam.storage.engine_pool).
UNOBSERVED_COMMIT_TOLD_AFTER = (0.5, 5.0, 35.0)

_TEXT_WRITE = re.compile(
    r"\s*(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|REPLACE\s+INTO|UPDATE(?:\s+OR\s+\w+)?|DELETE\s+FROM)\s+[\"`\[]?(\w+)",
    re.IGNORECASE,
)


def subscribe(listener: Listener) -> Callable[[], None]:
    """Have the running event loop call ``listener`` with the tables of every committed
    transaction that wrote a row: whoever reads the database then sees the rows.

    Returns the function that ends the subscription; a call already under way may follow it.
    """
    subscriber = (asyncio.get_running_loop(), listener)
    _subscribers.append(subscriber)
    return lambda: _subscribers.remove(subscriber)


def _tell(tables: frozenset[str]) -> None:
    for loop, listener in list(_subscribers):
        try:
            loop.call_soon_threadsafe(listener, tables)
        except RuntimeError:  # its loop is closed, so nobody is listening there
            logger.warning("Could not tell of the writes to %s", sorted(tables), exc_info=True)


class WrittenTables:
    """The tables an open transaction has written rows of, savepoint by savepoint."""

    def __init__(self) -> None:
        self._levels: list[set[str]] = [set()]
        self._changes = 0

    def begin(self, connection: Connection) -> None:
        """A transaction starts on this connection; what an earlier one wrote is settled."""
        self.forget()
        self._changes = _row_changes(connection)
        _open[connection] = self

    def forget(self) -> None:
        for level in self._levels:
            level.clear()

    def note(self, connection: Connection, table: str) -> None:
        """A statement on ``table`` has run. One that matched no row wrote nothing."""
        changes = _row_changes(connection)
        if changes != self._changes:
            self._levels[-1].add(table)
        self._changes = changes

    @contextmanager
    def savepoint(self) -> Iterator[None]:
        """Around a savepoint: what it wrote counts only if it is left without an error."""
        self._levels.append(set())
        kept = False
        try:
            yield
            kept = True
        finally:
            inner = self._levels.pop()
            if kept:
                self._levels[-1] |= inner

    def tell(self, *, observed: bool = True) -> None:
        """The commit call has returned, or (not ``observed``) its caller was cancelled in it."""
        tables = frozenset().union(*self._levels)
        self.forget()
        if not tables:
            return
        try:
            if observed:
                _tell(tables)
            else:
                loop = asyncio.get_running_loop()
                for seconds in UNOBSERVED_COMMIT_TOLD_AFTER:
                    loop.call_later(seconds, _tell, tables)
        except Exception:  # noqa: BLE001 - the write is made; telling of it must not fail it
            logger.warning("Could not tell of the writes to %s", sorted(tables), exc_info=True)


# The open transactions of TrackedSessions, by the connection they run on.
_open: WeakKeyDictionary[Connection, WrittenTables] = WeakKeyDictionary()


class TrackedSession(Session):
    """A session that keeps the tables its transaction has written rows of."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.written = WrittenTables()


def observe(engine: Engine) -> None:
    """Note the writes TrackedSessions make through this SQLite engine."""
    event.listen(engine, "after_cursor_execute", _note_write)


@event.listens_for(TrackedSession, "after_begin")
def _follow(session: TrackedSession, transaction: SessionTransaction, connection: Connection) -> None:
    if transaction.nested:
        return
    with _unfailing():
        session.written.begin(connection)


def _note_write(conn: Connection, _cursor: Any, statement: str, _parameters: Any, context: Any, _many: bool) -> None:
    with _unfailing():
        if (written := _open.get(conn)) is not None and (table := _written_table(statement, context)) is not None:
            written.note(conn, table)


@contextmanager
def _unfailing() -> Iterator[None]:
    try:
        yield
    except Exception:  # noqa: BLE001 - the statement ran; keeping count of it must not fail it
        logger.warning("A write was not noted; pages showing it follow at their next poll", exc_info=True)


def _written_table(statement: str, context: Any) -> str | None:
    if context.isinsert or context.isupdate or context.isdelete:
        return context.compiled.statement.table.name
    match = _TEXT_WRITE.match(statement)
    return match[1].lower() if match else None


def _row_changes(connection: Connection) -> int:
    """Rows this connection has changed since it was opened. Unlike a cursor's count, it
    also knows whether a statement with RETURNING changed any."""
    return connection.connection.driver_connection.total_changes
