"""Use Codex 0.177.3's native queue when its CLI cannot address a fresh local TUI."""

from __future__ import annotations

import asyncio
import json
import secrets
import sqlite3
import time
import uuid
from collections.abc import Callable
from contextlib import closing

import psutil

from aiteam.api.codex_windows import WindowTarget
from aiteam.api.wake_push.codex_native_queue import is_queue_id, observe_writer_queue, queue_schema_supported
from aiteam.api.wake_push.transport import TransportResult
from aiteam.types import WakeReason, WakeStage

_QUEUE_LIMIT = 100
_TEXT_LIMIT = 1 << 20
_BUSY_TIMEOUT_SECONDS = 0.05


def is_missing_rollout(stderr: str, thread_id: str) -> bool:
    """Match only the pre-enqueue missing rollout diagnostic for this thread."""
    return is_queue_id(thread_id) and stderr.rstrip("\r\n") == (
        "Error: failed to queue session message: thread/queue/add failed: failed to read thread: "
        f"invalid thread-store request: no rollout found for thread id {thread_id} (code -32603)"
    )


async def queue_first_turn(
    target: WindowTarget, text: str, *, verify_live: Callable[[WindowTarget], bool],
) -> TransportResult:
    """Submit once after the caller establishes a matching CLI rejection and project scope."""
    return await asyncio.to_thread(_queue_first_turn, target, text, verify_live)


def _queue_first_turn(
    target: WindowTarget, text: str, verify_live: Callable[[WindowTarget], bool],
) -> TransportResult:
    if not text or len(text) > _TEXT_LIMIT or "\0" in text:
        return TransportResult(WakeStage.SKIPPED, WakeReason.TEMPLATE_INVALID)
    if target.kind != "standalone" or not target.window_unambiguous:
        return _window_unknown()

    try:
        queue = observe_writer_queue(target, exclusive_lock=True)
        if queue is None:
            return _window_unknown()
        # mode=rw leaves a missing file missing, even if it vanished after observation.
        uri = queue.path.as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=_BUSY_TIMEOUT_SECONDS, isolation_level=None)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            if db.execute("PRAGMA journal_mode").fetchone() != ("wal",) or not queue_schema_supported(db):
                return _incompatible("first-turn-schema")
            # The display check can involve terminal metadata. Do not hold a write lock while it runs.
            if not verify_live(target):
                return _window_unknown()
            db.execute("BEGIN IMMEDIATE")
            if not queue_schema_supported(db):
                return _incompatible("first-turn-schema")
            if observe_writer_queue(target, exclusive_lock=True) != queue:
                return _window_unknown()

            now_ms = time.time_ns() // 1_000_000
            payload = json.dumps({
                "UserInput": {
                    "content": [{"type": "text", "text": text, "text_elements": []}],
                    "client_id": _uuid7(now_ms),
                },
            }, ensure_ascii=False, separators=(",", ":"))
            if not _insert(db, target.thread_id, payload, now_ms):
                return _incompatible("first-turn-queue-full")
            try:
                db.commit()
            except sqlite3.Error:
                # The thread could already have consumed a committed row. The
                # caller must not try a second write on an ambiguous result.
                return TransportResult(WakeStage.FAILED, WakeReason.QUEUE_ERROR, detail="first-turn-commit-unknown")
    except sqlite3.Error:
        return _incompatible("first-turn-sqlite")
    except (OSError, ValueError, psutil.Error):
        return _window_unknown()
    return TransportResult(WakeStage.WRITTEN, detail="first-turn-native-queue")


def _uuid7(now_ms: int) -> str:
    value = (now_ms << 80) | (7 << 76) | (secrets.randbits(12) << 64)
    return str(uuid.UUID(int=value | (2 << 62) | secrets.randbits(62)))


def _insert(db: sqlite3.Connection, thread_id: str, payload: str, now_ms: int) -> bool:
    # The existing Codex triggers advance the revision in the same transaction.
    return db.execute(
        """
        INSERT INTO queued_items (id, thread_id, payload_json, queue_order, created_at_ms, updated_at_ms)
        SELECT ?, ?, ?, COALESCE((SELECT MAX(queue_order) FROM queued_items WHERE thread_id = ?), -1) + 1, ?, ?
        WHERE (SELECT COUNT(*) FROM queued_items WHERE thread_id = ?) < ?
        """,
        (_uuid7(now_ms), thread_id, payload, thread_id, now_ms, now_ms, thread_id, _QUEUE_LIMIT),
    ).rowcount == 1


def _window_unknown() -> TransportResult:
    return TransportResult(WakeStage.SKIPPED, WakeReason.CODEX_WINDOW_UNKNOWN, detail="first-turn-window-unknown")


def _incompatible(detail: str) -> TransportResult:
    return TransportResult(WakeStage.SKIPPED, WakeReason.QUEUE_INCOMPATIBLE, detail=detail)
