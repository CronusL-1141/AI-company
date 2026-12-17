"""The statements a database is really sent."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import event

from aiteam.storage.connection import get_engine


@contextmanager
def sent_statements(db_url: str) -> Iterator[list[tuple[str, tuple]]]:
    """(SQL, parameters) of every statement sent while this is open, in order."""
    sent: list[tuple[str, tuple]] = []

    def capture(_conn, _cursor, statement, parameters, _context, _many):
        sent.append((statement, tuple(parameters)))

    engine = get_engine(db_url).sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        yield sent
    finally:
        event.remove(engine, "before_cursor_execute", capture)
