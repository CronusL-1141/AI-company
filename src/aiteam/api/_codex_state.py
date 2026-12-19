"""Read native thread metadata from a Codex state database.

``read`` reads the verified writer's own file; ``read_path`` reads the user's file at a
known path when no writer is verified (metadata that needs none, such as a thread's name).
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

import psutil

from aiteam.api import codex_homes

if TYPE_CHECKING:
    from aiteam.api.codex_windows import WindowTarget

_T = TypeVar("_T")
_STATE_DB = "state_5.sqlite"
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _StateFile:
    path: Path
    device: int
    inode: int
    opened: bool
    snapshot: tuple[int, int] | None

    def uri(self) -> str:
        return _read_only_uri(self.path, immutable=self.snapshot is not None)


def _read_only_uri(path: Path, *, immutable: bool) -> str:
    # A plain read-only open of a checkpointed WAL database can create
    # sidecars. Immutable reads are safe only for a verified, quiet file.
    return path.as_uri() + "?mode=ro" + ("&immutable=1" if immutable else "")


def _query(uri: str, query: Callable[[sqlite3.Connection], _T | None]) -> _T | None:
    with closing(sqlite3.connect(uri, uri=True, timeout=0.05)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        return query(db)


def _has_live_wal(path: Path) -> bool:
    """Another writer may still have committed rows in the shared WAL."""
    if path.with_name(_STATE_DB + "-journal").exists():
        raise ValueError("Unresolved state journal")
    sidecars = [path.with_name(_STATE_DB + suffix) for suffix in ("-wal", "-shm")]
    if not any(sidecar.exists() for sidecar in sidecars):
        return False
    if any(codex_homes.owned_file(path.parent, sidecar) is None for sidecar in sidecars):
        raise ValueError("Incomplete state WAL")
    return True


def _state_file(process: psutil.Process, writer: WindowTarget) -> _StateFile | None:
    files = process.open_files()
    paths = {Path(file.path) for file in files if Path(file.path).name == _STATE_DB}
    if len(paths) > 1:
        return None
    if paths:
        path = next(iter(paths))
        directory = writer.sqlite_home or path.parent
        if writer.codex_home is not None and writer.routing_known:
            directory = codex_homes.sqlite_directory(writer.codex_home, directory)
    else:
        # Only a successful enumeration with zero state files indicates a possible
        # idle pool. Shared servers still require an open database.
        if writer.kind != "standalone" or not writer.routing_known or writer.codex_home is None:
            return None
        directory = codex_homes.sqlite_directory(writer.codex_home, writer.sqlite_home)
        if not directory.is_absolute():
            return None
        # A live queue can disprove a profile edited since launch. Its
        # absence cannot identify a different directory or authorize a read.
        if any(not codex_homes.same_directory(directory, Path(file.path).parent)
               for file in files if Path(file.path).name == "queue_1.sqlite"):
            return None
        path = directory.resolve(strict=True) / _STATE_DB
    info = codex_homes.owned_file(directory, path)
    if info is None or path.resolve(strict=True) != path:
        return None
    snapshot = None if paths or _has_live_wal(path) else (info.st_size, info.st_mtime_ns)
    return _StateFile(path, info.st_dev, info.st_ino, bool(paths), snapshot)


def read(process: psutil.Process, query: Callable[[sqlite3.Connection], _T | None],
         *, writer: WindowTarget) -> _T | None:
    """Read one owned state file. Callers verify the process generation around the read."""
    try:
        source = _state_file(process, writer)
        if source is None:
            return None
        result = _query(source.uri(), query)
        if result is not None and _state_file(process, writer) == source:
            return result
    except (sqlite3.Error, psutil.Error, OSError, RuntimeError, ValueError):
        return None
    return None


def read_path(path: Path, query: Callable[[sqlite3.Connection], _T]) -> _T | None:
    """Read the user's own state file at ``path``; None when it is absent or cannot be read.

    The file must be a same-user regular file with no link below its directory. A quiet
    file (no WAL sidecars) is read immutable, so the read never creates a sidecar; a live
    one goes through its writer's sidecars.
    """
    try:
        if codex_homes.owned_file(path.parent, path) is None:
            return None
        return _query(_read_only_uri(path, immutable=not _has_live_wal(path)), query)
    except (sqlite3.Error, OSError, RuntimeError, ValueError) as error:
        log.warning("Codex state file %s could not be read (%s)", path, type(error).__name__)
        return None


def thread_names(db: sqlite3.Connection, thread_ids: Sequence[str]) -> dict[str, tuple[str, str]]:
    """Each found thread's (name, title): the host's rename, user or automatic, and its first prompt.

    A column this Codex version does not have reads as empty.
    """
    columns = {row[1] for row in db.execute("PRAGMA table_info(threads)")}
    picked = [f"coalesce({column}, '')" if column in columns else "''" for column in ("name", "title")]
    rows = db.execute(
        f"SELECT id, {', '.join(picked)} FROM threads WHERE id IN (SELECT value FROM json_each(?))",
        (json.dumps(list(thread_ids)),),
    ).fetchall()
    return {row[0]: (row[1], row[2]) for row in rows}


def thread_cwd(db: sqlite3.Connection, thread_id: str, *, launch_root: bool) -> Path | None:
    query = "SELECT cwd FROM threads WHERE id = ?"
    if launch_root:
        query += (
            " AND archived = 0 AND source IN ('cli', 'vscode', 'mcp', 'exec')"
            " AND (thread_source IS NULL OR thread_source = 'user') AND attached_thread_parent_id IS NULL"
        )
    row = db.execute(query, (thread_id,)).fetchone()
    return _absolute_path(row[0]) if row else None


def _absolute_path(cwd: object) -> Path | None:
    path = Path(cwd) if isinstance(cwd, str) else None
    return path if path is not None and path.is_absolute() else None


@dataclass(frozen=True)
class _Thread:
    thread_id: str
    cwd: str
    archived: int
    source: str
    thread_source: str | None
    attached_parent: str | None
    spawn_parent: str | None

    def is_cli_root(self) -> bool:
        return (
            self.archived == 0 and self.source == "cli" and self.thread_source == "user"
            and self.attached_parent is None and self.spawn_parent is None
        )

    def is_direct_child_of(self, root_id: str) -> bool:
        if (self.archived not in (0, 1) or self.thread_source != "subagent" or self.spawn_parent != root_id
                or self.attached_parent not in {None, root_id}):
            return False
        try:
            spawn = json.loads(self.source)["subagent"]["thread_spawn"]
            return spawn["parent_thread_id"] == root_id and type(spawn["depth"]) is int and spawn["depth"] == 1
        except (ValueError, TypeError, KeyError, RecursionError):
            return False


@dataclass(frozen=True)
class StandaloneRoot:
    thread_id: str
    cwd: Path


def standalone_root(db: sqlite3.Connection, thread_ids: Sequence[str]) -> StandaloneRoot | None:
    """Require one writable CLI root and a proven direct child for every extra lock."""
    placeholders = ", ".join("?" for _ in thread_ids)
    # Running and archived subagents can both retain locks. Require the spawn edge and native source to agree.
    rows = db.execute(f"""
        SELECT t.id, t.cwd, t.archived, t.source, t.thread_source, t.attached_thread_parent_id, e.parent_thread_id
        FROM threads t LEFT JOIN thread_spawn_edges e ON e.child_thread_id = t.id
        WHERE t.id IN ({placeholders})
    """, tuple(thread_ids)).fetchall()
    if len(rows) != len(thread_ids) or {row[0] for row in rows} != set(thread_ids):
        return None
    threads = [_Thread(*row) for row in rows]
    roots = [thread for thread in threads if thread.is_cli_root()]
    if len(roots) != 1:
        return None
    root = roots[0]
    if not all(thread.is_direct_child_of(root.thread_id) for thread in threads if thread is not root):
        return None
    cwd = _absolute_path(root.cwd)
    return StandaloneRoot(root.thread_id, cwd) if cwd is not None else None
