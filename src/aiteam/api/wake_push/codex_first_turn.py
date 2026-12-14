"""Use Codex 0.177.3's native queue when its CLI cannot address a fresh local TUI."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import time
import uuid
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import psutil

from aiteam.api.codex_window_locks import WRITER_LOCK_DIR, WriterLock, writer_locks
from aiteam.api.codex_windows import WindowTarget, verified_process
from aiteam.api.wake_push.transport import TransportResult
from aiteam.services import managed_paths
from aiteam.types import WakeReason, WakeStage

_THREAD_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_QUEUE_NAME = "queue_1.sqlite"
_QUEUE_LIMIT = 100
_TEXT_LIMIT = 1 << 20
_BUSY_TIMEOUT_SECONDS = 0.05

# SQLx SHA-384 for state/queue_migrations of Codex
# 58a34cdec07973026e933ce8ee6d436df11d22b9 (rust-v0.177.3).
_MIGRATIONS = (
    (1, 1, "CEA113C9A74FE4ED12CF41951B57C66CA375A14A722AC28D41BC06A096ED3E1D777AC0710C5377E8CD75F645C99CA03C"),
    (2, 1, "983A2B17B454FEB00D7C221D7F556E900E7F9ADE4AEF395E854ED9093FA21237FD3FD93F99C66758B489C0F376F56570"),
)
# Digest of the sorted, whitespace-normalized native queue tables, index and
# triggers. Migration hashes alone would miss manually modified schema objects.
_QUEUE_SCHEMA_SHA256 = "c62a50aa5f54943b6ef4b3e3efff46120fd755694f9b2a1b315ec1a85a4ce3e6"


@dataclass(frozen=True)
class _QueueFile:
    path: Path
    device: int
    inode: int
    lock: WriterLock


def is_missing_rollout(stderr: str, thread_id: str) -> bool:
    """Match only the pre-enqueue missing rollout diagnostic for this thread."""
    return _THREAD_ID.fullmatch(thread_id) is not None and stderr.rstrip("\r\n") == (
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
    try:
        window = _observed_queue(target)
        if window is None:
            return _window_unknown()
    except (OSError, ValueError, psutil.Error):
        return _window_unknown()

    try:
        # mode=rw leaves a missing file missing, even if it vanished after observation.
        uri = window.path.as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=_BUSY_TIMEOUT_SECONDS, isolation_level=None)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            if db.execute("PRAGMA journal_mode").fetchone() != ("wal",) or not _schema_supported(db):
                return _incompatible("first-turn-schema")
            # The display check can involve terminal metadata. Do not hold a write lock while it runs.
            if not verify_live(target):
                return _window_unknown()
            db.execute("BEGIN IMMEDIATE")
            if not _schema_supported(db):
                return _incompatible("first-turn-schema")
            if _observed_queue(target) != window:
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


def _observed_queue(target: WindowTarget) -> _QueueFile | None:
    home = target.codex_home
    if (
        home is None or target.kind != "standalone" or not target.routing_known
        or not target.window_unambiguous or _THREAD_ID.fullmatch(target.thread_id) is None
        or not _owned_directory(home)
    ):
        return None

    process = verified_process(target.pid, target.process_start_token).process
    locks = writer_locks(target.pid)
    if len(locks) != 1:
        return None
    lock = locks[0]
    lock_path = home / WRITER_LOCK_DIR / f"{target.thread_id}.lock"
    managed_paths.check(lock_path.parent, lock_path)
    lock_info = lock_path.stat()
    if (
        lock.path.name != lock_path.name or lock.thread_id != target.thread_id
        or not lock.path.parent.samefile(lock_path.parent)
        or not lock.same_file(lock_info) or lock_info.st_uid != os.getuid()
    ):
        return None

    paths = {Path(file.path) for file in process.open_files() if Path(file.path).name == _QUEUE_NAME}
    if len(paths) != 1:
        return None
    path = paths.pop()
    if not _owned_directory(path.parent):
        return None
    managed_paths.check(path.parent, path)
    info = path.stat()
    if not _owned_file(info):
        return None
    for suffix in ("-wal", "-shm"):
        try:
            companion = path.with_name(path.name + suffix)
            managed_paths.check(path.parent, companion)
            sidecar = companion.stat()
        except FileNotFoundError:
            continue
        if not _owned_file(sidecar):
            return None
    return _QueueFile(path, info.st_dev, info.st_ino, lock)


def _owned_directory(path: Path) -> bool:
    if not path.is_absolute() or path.resolve(strict=True) != path:
        return False
    info = path.stat()
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()


def _owned_file(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1


def _schema_supported(db: sqlite3.Connection) -> bool:
    rows = db.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema "
        "WHERE name NOT GLOB 'sqlite_*' ORDER BY name"
    ).fetchall()
    tracker = [row for row in rows if row[1] == "_sqlx_migrations"]
    if len(tracker) != 1 or tracker[0][:3] != ("table", "_sqlx_migrations", "_sqlx_migrations"):
        return False
    schema = "\n".join(
        "|".join((kind, name, table, " ".join(sql.split())))
        for kind, name, table, sql in rows if name != "_sqlx_migrations" and sql is not None
    )
    if hashlib.sha256(schema.encode()).hexdigest() != _QUEUE_SCHEMA_SHA256:
        return False
    migrations = db.execute(
        "SELECT version, success, hex(checksum) FROM _sqlx_migrations ORDER BY version"
    ).fetchall()
    return tuple(migrations) == _MIGRATIONS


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
