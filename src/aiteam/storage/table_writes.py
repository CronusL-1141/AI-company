"""Which tables this process has written, known at the one place every write passes.

What a page shows follows from rows, and rows are written in many places, some of which
announce nothing (a session's container team, a failure analysis, an agent's status).
Listeners here learn of every committed write whoever made it, so nothing has to
remember to announce itself.

Seen: every statement on an engine of the pool (aiteam.storage.engine_pool), ORM or
text. Not seen: what another process writes to the same file.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from sqlalchemy import Engine, event

Listener = Callable[[frozenset[str]], None]

_listeners: list[Listener] = []

# Keys of the sets kept with a connection (Connection.info) from a write to its checkin.
_WRITTEN = "aiteam_written_tables"
_COMMITTED = "aiteam_committed_tables"

_TEXT_WRITE = re.compile(
    r"\s*(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|REPLACE\s+INTO|UPDATE(?:\s+OR\s+\w+)?|DELETE\s+FROM)\s+[\"`\[]?(\w+)",
    re.IGNORECASE,
)


def subscribe(listener: Listener) -> Callable[[], None]:
    """Call ``listener`` with the tables of every committed transaction that wrote a row.

    It runs on the writer's thread, after the commit: a read it triggers sees the rows.
    Returns the function that ends the subscription.
    """
    _listeners.append(listener)
    return lambda: _listeners.remove(listener)


def observe(engine: Engine) -> None:
    """Report the writes made through this engine."""
    event.listen(engine, "after_cursor_execute", _note_write)
    event.listen(engine, "commit", _note_commit)
    event.listen(engine, "rollback", _note_rollback)
    event.listen(engine, "checkin", _report)


def _note_write(conn: Any, cursor: Any, statement: str, _parameters: Any, context: Any, _many: bool) -> None:
    table = _written_table(statement, context)
    # An update that matched nothing changed nothing; with RETURNING the count is unknown (-1).
    if table is not None and cursor.rowcount != 0:
        conn.info.setdefault(_WRITTEN, set()).add(table)


def _written_table(statement: str, context: Any) -> str | None:
    if context.isinsert or context.isupdate or context.isdelete:
        return context.compiled.statement.table.name
    match = _TEXT_WRITE.match(statement)
    return match[1].lower() if match else None


def _note_commit(conn: Any) -> None:
    conn.info.setdefault(_COMMITTED, set()).update(conn.info.pop(_WRITTEN, ()))


def _note_rollback(conn: Any) -> None:
    conn.info.pop(_WRITTEN, None)


def _report(_dbapi_connection: Any, record: Any) -> None:
    """The connection is back in the pool, so its commit is done."""
    record.info.pop(_WRITTEN, None)
    if tables := frozenset(record.info.pop(_COMMITTED, ())):
        for listener in list(_listeners):
            listener(tables)
