"""What a SQLite database is on disk, file by file: whether a step wrote to it.

A step that only reads a database leaves the same state behind: the database file,
its WAL and its rollback journal byte for byte, and no auxiliary file appearing or
going away. The shared-memory index (``-shm``) counts by whether it exists: a reader
of a database that has one updates it in place, which writes nothing to the data.

Shared by I43 (scripts/check_service_lock.py) and the tests of starts that must leave
a database untouched; tests load it from this directory as the checks' modules are.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

_BY_CONTENT = ("", "-wal", "-journal")
_INDEX = "-shm"
_PRESENT = "present"


def _sha256(path: Path) -> str | None:
    try:
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    except FileNotFoundError:
        return None


def file_state(database: Path) -> dict[str, str | None]:
    """Each file of *database* by name: the sha256 of its bytes (the -shm index:
    "present"), or None when it does not exist. Equal states, nothing written."""
    state = {database.name + suffix: _sha256(database.with_name(database.name + suffix)) for suffix in _BY_CONTENT}
    index = database.with_name(database.name + _INDEX)
    state[index.name] = _PRESENT if index.exists() else None
    return state
