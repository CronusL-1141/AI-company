"""Read native thread metadata through the writer's open state database."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

import psutil

_T = TypeVar("_T")
_STATE_DB = "state_5.sqlite"


def _open_state_paths(process: psutil.Process) -> set[Path]:
    return {Path(file.path) for file in process.open_files() if Path(file.path).name == _STATE_DB}


def read(process: psutil.Process, query: Callable[[sqlite3.Connection], _T | None],
         *, sqlite_home: Path | None = None, recheck_open: bool = False) -> _T | None:
    """Read one owned state file. Callers verify the process generation around the read."""
    try:
        paths = _open_state_paths(process)
        if len(paths) != 1:
            return None
        path = next(iter(paths))
        if sqlite_home is not None and path.parent != sqlite_home:
            return None
        info = path.stat()
        if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode) or path.resolve(strict=True) != path:
            return None
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.05)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            result = query(db)
        if (result is not None and (not recheck_open or _open_state_paths(process) == paths)
                and os.path.samestat(info, path.stat())):
            return result
    except (sqlite3.Error, psutil.Error, OSError, RuntimeError, ValueError):
        return None
    return None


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

    def is_archived_child_of(self, root_id: str) -> bool:
        if (self.archived != 1 or self.thread_source != "subagent" or self.spawn_parent != root_id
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
    """Require one writable CLI root and an archived direct child for every extra lock."""
    placeholders = ", ".join("?" for _ in thread_ids)
    # A spawn edge can stay open after archival. The edge supplies lineage and the thread supplies archive state.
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
    if not all(thread.is_archived_child_of(root.thread_id) for thread in threads if thread is not root):
        return None
    cwd = _absolute_path(root.cwd)
    return StandaloneRoot(root.thread_id, cwd) if cwd is not None else None
