"""Read one already acknowledged OS wake from its native Codex writer's queue."""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing

import psutil

from aiteam.api.codex_windows import WindowTarget
from aiteam.api.wake_push.codex_native_queue import is_queue_id, observe_writer_queue, queue_schema_supported

logger = logging.getLogger(__name__)
_OWN_WAKE = """
    SELECT json_array_length(payload_json, '$.UserInput.content') = 1
       AND json_extract(payload_json, '$.UserInput.content[0].type') = 'text'
       AND json_type(payload_json, '$.UserInput.content[0].text') = 'text'
       AND substr(CAST(json_extract(payload_json, '$.UserInput.content[0].text') AS BLOB), -length(?1))
           = CAST(?1 AS BLOB)
    FROM queued_items INDEXED BY sqlite_autoindex_queued_items_1
    WHERE id = ?2 AND thread_id = ?3
"""


def still_queued(writer: WindowTarget, queue_item_id: str, wake_id: str) -> bool | None:
    """Read a trusted OS ledger's exact receipt, returning None if it cannot be resolved."""
    if not is_queue_id(queue_item_id) or not is_queue_id(wake_id):
        return None
    try:
        queue = observe_writer_queue(writer)
        if queue is None:
            return None
        with closing(sqlite3.connect(queue.path.as_uri() + "?mode=ro", uri=True, timeout=0.05)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            if db.execute("PRAGMA journal_mode").fetchone() != ("wal",) or not queue_schema_supported(db):
                return None
            if observe_writer_queue(writer) != queue:
                return None
            # The CLI generates a separate client ID. Both delivery paths carry the same marker.
            marker = f"\n[AI Team OS wake {wake_id}]"
            row = db.execute(_OWN_WAKE, (marker, queue_item_id, writer.thread_id)).fetchone()
        if observe_writer_queue(writer) != queue:
            return None
        if row is None:
            return False
        return True if row == (1,) else None
    except (OSError, psutil.Error, sqlite3.Error, RuntimeError, ValueError) as exc:
        logger.debug("Codex queue observation unavailable (%s)", type(exc).__name__)
        return None
