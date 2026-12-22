"""Rows as the next version writes them: the values of compressible columns stored compressed.

This version only reads them (aiteam.compressed_text). A test writes its rows through the
product, reads them, turns some into the compressed form in place, and reads again.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from aiteam.compressed_text import CODEX_USAGE_OBSERVATION, NO_DICTIONARY, encode

# Column -> the dictionary the next version compresses it with.
COLUMNS = {
    ("codex_usage_observations", "payload"): CODEX_USAGE_OBSERVATION,
    ("agent_activities", "input_summary"): NO_DICTIONARY,
    ("agent_activities", "output_summary"): NO_DICTIONARY,
}


def compress_rows(database: Path, *, every: int = 1) -> int:
    """Store every ``every``-th row's values compressed, where that is smaller; how many it changed."""
    changed = 0
    with sqlite3.connect(database) as conn:
        for (table, column), dictionary in COLUMNS.items():
            rows = conn.execute(
                f"SELECT rowid, {column} FROM {table} WHERE typeof({column}) = 'text' ORDER BY rowid").fetchall()
            stored = [(value, rowid) for rowid, text in rows[::every]
                      if isinstance(value := encode(text, dictionary), bytes)]
            conn.executemany(f"UPDATE {table} SET {column} = ? WHERE rowid = ?", stored)
            changed += len(stored)
    conn.close()
    return changed


def damage(database: Path, table: str, column: str, where: str) -> None:
    """Cut the compressed value of one row short, as a write that did not finish leaves it."""
    with sqlite3.connect(database) as conn:
        done = conn.execute(f"UPDATE {table} SET {column} = CAST(substr({column}, 1, length({column}) - 5) AS BLOB) "
                            f"WHERE typeof({column}) = 'blob' AND {where}")
        assert done.rowcount == 1, f"{table} rows with a compressed {column} where {where}: {done.rowcount}"
    conn.close()


def forms(database: Path, table: str, column: str) -> dict[str, int]:
    """How many rows hold ``column`` in each storage form."""
    conn = sqlite3.connect(database)
    try:
        return dict(conn.execute(f"SELECT typeof({column}), count(*) FROM {table} GROUP BY 1"))
    finally:
        conn.close()
