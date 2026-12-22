"""Columns whose text may be stored compressed (aiteam.compressed_text), read back as text.

The declared type stays what it was (TEXT, JSON), so a table looks as before. Every way
of reading such a column goes through its type here:

* the ORM, and a Core select of the column: the type decodes the result;
* raw SQL: select the whole column and name its type (``text(...).columns(name=CompressedText)``);
  SQL functions such as ``substr`` or ``json_extract`` see the stored form;
* a JSON field inside a statement: ``Model.column["key"]``, which decodes in SQLite
  through a function every connection of the engine pool has (``register``);
* a stored value already in hand: ``plain`` of the type.

A value that cannot be read back is logged and stands in as ``unreadable`` (a note in a
text, null in JSON), so the other rows of a statement are read as always. Readers that
count what they could not read count it like any other record that does not validate.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, ClassVar

from sqlalchemy import JSON, Text, case, func, type_coerce
from sqlalchemy.types import TypeDecorator

from aiteam.compressed_text import decode_or

_SQL_FUNCTION = "aiteam_json_text"


class CompressedText(TypeDecorator):
    """A text column that may hold compressed values."""

    impl = Text
    cache_ok = True
    unreadable: ClassVar[str] = "（内容已损坏，无法读取）"

    @classmethod
    def plain(cls, stored: Any) -> Any:
        """The text of a stored value (text, compressed text or None)."""
        return decode_or(stored, cls.unreadable)

    def process_result_value(self, value: Any, dialect: Any) -> Any:
        return self.plain(value)


class CompressedJSON(TypeDecorator):
    """A JSON column that may hold its text compressed."""

    impl = JSON
    cache_ok = True
    unreadable: ClassVar[str] = "null"

    @classmethod
    def plain(cls, stored: Any) -> Any:
        """The JSON text of a stored value (text, compressed text or None)."""
        return decode_or(stored, cls.unreadable)

    def result_processor(self, dialect: Any, coltype: Any) -> Callable[[Any], Any]:
        # Not process_result_value: that one runs after the JSON is parsed, and here the
        # text has to be there before.
        parse = self.impl_instance.result_processor(dialect, coltype)
        return lambda stored: parse(self.plain(stored))

    class Comparator(TypeDecorator.Comparator, JSON.Comparator):
        """``column["key"]`` in a statement reads the field of either form."""

        __slots__ = ()

        def __getitem__(self, index: Any) -> Any:
            stored = self.expr
            # Text goes to json_extract as it is; only a BLOB costs a call into Python.
            text = case((func.typeof(stored) == "blob", getattr(func, _SQL_FUNCTION)(stored)),
                        else_=type_coerce(stored, Text))
            return type_coerce(text, JSON)[index]

    comparator_factory = Comparator


def register(dbapi_connection: Any) -> None:
    """Give a connection the function that ``CompressedJSON`` fields call inside SQLite."""
    dbapi_connection.create_function(_SQL_FUNCTION, 1, CompressedJSON.plain, deterministic=True)
