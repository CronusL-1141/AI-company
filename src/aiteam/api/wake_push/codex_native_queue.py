"""Identify the native Codex queue files held by a thread's writer."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import stat
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from aiteam.api.codex_window_locks import WRITER_LOCK_DIR, WriterLock, file_descriptor_matches, writer_locks
from aiteam.api.codex_windows import VerifiedProcess, WindowTarget, verified_process
from aiteam.services import managed_paths

_QUEUE_DB_NAME = "queue_1.sqlite"
_QUEUE_FILES = (_QUEUE_DB_NAME, _QUEUE_DB_NAME + "-wal", _QUEUE_DB_NAME + "-shm")
_QUEUE_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")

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
class _WriterQueue:
    path: Path
    identity: VerifiedProcess
    lock: WriterLock
    directory_identity: tuple[int, int, int]
    file_identities: tuple[tuple[int, int], ...]


def is_queue_id(value: object) -> bool:
    """Check the canonical UUID form used by native queue IDs and OS wake IDs."""
    return isinstance(value, str) and _QUEUE_ID.fullmatch(value) is not None


def observe_writer_queue(writer: WindowTarget, *, exclusive_lock: bool = False) -> _WriterQueue | None:
    """Verify the writer's queue before opening it and capture identity for later comparisons."""
    home = writer.codex_home
    if (home is None or not writer.routing_known or not is_queue_id(writer.thread_id)
            or _owned_directory(home) is None):
        return None
    identity = verified_process(writer.pid, writer.process_start_token, native=True, live=True)
    lock = _matching_lock(writer, home, exclusive_lock=exclusive_lock)
    if lock is None:
        return None

    descriptors: dict[Path, list[int]] = defaultdict(list)
    for entry in identity.process.open_files():
        path = Path(entry.path)
        if path.name in _QUEUE_FILES:
            descriptors[path].append(entry.fd)
    paths = [path for path in descriptors if path.name == _QUEUE_DB_NAME]
    if len(paths) != 1:
        return None
    path = paths[0]
    if writer.sqlite_home is not None and path.parent != writer.sqlite_home:
        return None
    directory = _owned_directory(path.parent)
    if directory is None:
        return None
    # Tracking entry changes also detects a queue file being swapped out and back.
    directory_identity = (directory.st_dev, directory.st_ino, directory.st_ctime_ns)
    files = _queue_file_identities(writer.pid, path, descriptors)
    if files is None or verified_process(writer.pid, writer.process_start_token, native=True, live=True) != identity:
        return None
    return _WriterQueue(path, identity, lock, directory_identity, files)


def _matching_lock(writer: WindowTarget, home: Path, *, exclusive_lock: bool) -> WriterLock | None:
    locks = writer_locks(writer.pid)
    if exclusive_lock and len(locks) != 1:
        return None

    lock_dir = home / WRITER_LOCK_DIR
    expected = lock_dir / f"{writer.thread_id}.lock"
    # First-turn writing supports a linked lock root when the held lock belongs to that same directory.
    root = lock_dir if exclusive_lock else home
    for lock in locks:
        if lock.thread_id != writer.thread_id or lock.path.name != expected.name:
            continue
        if not exclusive_lock and lock.path != expected:
            continue
        info = _checked_stat(root, expected)
        if _owned_queue_file(info) and lock.same_file(info) and lock_dir.samefile(lock.path.parent):
            return lock
    return None


def _queue_file_identities(
    pid: int, queue_path: Path, descriptors: dict[Path, list[int]],
) -> tuple[tuple[int, int], ...] | None:
    files = []
    # SQLite's WAL reader can require both sidecars. Require existing native
    # files held by the writer before either path opens the database.
    for name in _QUEUE_FILES:
        path = queue_path.with_name(name)
        info = _checked_stat(queue_path.parent, path)
        if not _owned_queue_file(info) or not any(
            file_descriptor_matches(pid, fd, path, info) for fd in descriptors.get(path, ())
        ):
            return None
        files.append((info.st_dev, info.st_ino))
    return tuple(files)


def _owned_directory(path: Path) -> os.stat_result | None:
    if not path.is_absolute() or path.resolve(strict=True) != path:
        return None
    info = _checked_stat(path.parent, path)
    return info if stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() else None


def _checked_stat(root: Path, path: Path) -> os.stat_result:
    managed_paths.check(root, path)
    info = path.stat()
    managed_paths.check(root, path)
    return info


def _owned_queue_file(info: os.stat_result) -> bool:
    """Require a regular file owned by this user with a single hard link."""
    return stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1


def queue_schema_supported(db: sqlite3.Connection) -> bool:
    """Verify the native queue schema and migration provenance."""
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
