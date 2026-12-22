"""Read-only scan for stored values that reads fail on or cannot show.

Two kinds: lone surrogates inside JSON text, and compressed text (aiteam.compressed_text)
that does not decode.

A lone surrogate has no UTF-8 encoding, so a TEXT column refuses it, but a JSON
column stores it as an ASCII escape and the write succeeds. From then on every
read that serializes the row fails: one poisoned ``memories.source_refs`` cell
made ``GET /api/memories`` answer 400 and silently emptied the direction layer
of every session start. The API now refuses such bodies; this scan finds rows
written before that, or by a path that never went through a request body.

A compressed value that is damaged fails no read: a note or null stands in for it
(aiteam.storage.compressed_columns), so this scan and the log are where it shows.

Standard library plus the two modules below only, and no import of the storage
package: that package creates the data directory and migrates old databases at
import time, which a health check must not do.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from aiteam.compressed_text import UnreadableTextError, decode
from aiteam.database_path import default_db_path as default_db_path
from aiteam.surrogates import has_lone_surrogate

# Only each table's most recent rows are read. events passes a million rows and the
# telemetry payload tables tens of thousands, where a full scan costs seconds; the
# tables agents write text into are mostly smaller than the window. A new
# poisoning is always among the recent rows.
ROW_WINDOW = 10_000
_SAMPLE_IDS = 5


def _poisoned(value: object) -> bool:
    # A stored surrogate is always a \uDxxx escape: most compressed values need no parsing.
    if not isinstance(value, str) or "\\ud" not in value.lower():
        return False
    try:
        return has_lone_surrogate(json.loads(value))
    except ValueError:
        return False


def _text_affinity(declared: object) -> bool:
    """Columns that can hold JSON text: JSON columns and plain TEXT/VARCHAR ones.

    Some TEXT columns are filled with ``json.dumps`` output (ecosystem profile topics,
    repo event payloads, index diff details), so the column type alone misses them.
    """
    kind = str(declared).upper()
    return any(token in kind for token in ("JSON", "TEXT", "CHAR", "CLOB"))


def scan_lone_surrogates(db_path: Path, *, row_window: int = ROW_WINDOW) -> dict[str, Any]:
    """Every cell whose JSON text decodes to a lone surrogate, and every compressed cell
    that does not decode, grouped by column.

    Scans every text-affinity column; a cell counts as poisoned only when it parses as
    JSON and the decoded value holds a lone surrogate. Returns ``status`` clean /
    poisoned / unreadable (poisoned when both) / unavailable, ``hits`` and ``unreadable``
    [{column, rows, ids}], ``row_window`` (rows read per table, newest first; 0 reads
    every row) and ``elapsed_ms``. Opens the file read-only; never writes.
    """
    started = time.monotonic()
    if not db_path.is_file():
        return {"status": "unavailable", "reason": "database not found"}
    con = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    try:
        hits, unreadable = [], []
        tables = [row[0] for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
        for table in tables:
            info = con.execute(f"PRAGMA table_info('{table}')").fetchall()
            key = "id" if any(col[1] == "id" for col in info) else "rowid"
            for column in [col[1] for col in info if _text_affinity(col[2])]:
                # Cheap prefilter by the escape (see _poisoned), which compressed text does not show.
                where = (f"(typeof(\"{column}\") = 'blob'"
                         f" OR instr(lower(CAST(\"{column}\" AS TEXT)), '\\ud') > 0)")
                if row_window > 0:
                    where += (f" AND rowid > (SELECT COALESCE(MAX(rowid), 0) FROM \"{table}\")"
                              f" - {int(row_window)}")
                poisoned, damaged = [], []
                for row_id, value in con.execute(f"SELECT {key}, \"{column}\" FROM \"{table}\" WHERE {where}"):
                    try:
                        if _poisoned(decode(value)):
                            poisoned.append(str(row_id))
                    except UnreadableTextError:
                        damaged.append(str(row_id))
                for found, ids in ((hits, poisoned), (unreadable, damaged)):
                    if ids:
                        found.append({"column": f"{table}.{column}", "rows": len(ids), "ids": ids[:_SAMPLE_IDS]})
    except sqlite3.Error as exc:
        return {"status": "unavailable", "reason": type(exc).__name__}
    finally:
        con.close()
    return {
        "status": "poisoned" if hits else "unreadable" if unreadable else "clean",
        "hits": hits,
        "unreadable": unreadable,
        "row_window": row_window,
        "elapsed_ms": round((time.monotonic() - started) * 1000),
    }
