"""Locate the database file without importing the storage engine."""

from __future__ import annotations

import os
from pathlib import Path

from aiteam.paths import DB_NAME, DataDirMissing, os_data_dir

DATABASE_HEADER = "X-Aiteam-Database"


class AmbiguousDatabasePathError(ValueError):
    """SQLite would use different sidecars if the hard-link spelling changes."""


def sqlite_url(path: Path) -> str:
    """Plain paths only. A query delimiter would make the engine open a different file."""
    if "?" in str(path):
        raise ValueError(f"SQLite 无法区分文件名中的问号与连接参数，未打开数据库 {path}。")
    return f"sqlite+aiosqlite:///{path}"


def default_db_path() -> Path:
    """Resolve the configured path without creating it or touching the database."""
    override = os.environ.get("AITEAM_DB_PATH")
    if override:
        return Path(override).expanduser()
    return os_data_dir() / DB_NAME


def same_database(left: Path, right: Path) -> bool:
    """Recognize links to an existing file and directory aliases before first start."""
    try:
        return left == right or left.resolve() == right.resolve() or left.samefile(right)
    except (OSError, RuntimeError, ValueError):
        return False


def resolve_database(path: Path) -> Path:
    """Use the real file's spelling, or the one recorded for a hard-linked file."""
    real = path.expanduser().resolve()
    try:
        info = real.stat()
    except FileNotFoundError:
        return real
    if info.st_nlink <= 1 or not real.is_file():
        return real

    from aiteam.storage.local_service import ServiceRecordUnreadable, registered_database_names

    try:
        root = os_data_dir().resolve()
    except DataDirMissing:
        root = real.parent
    try:
        candidates = {
            candidate.resolve()
            for directory in {real.parent, root}
            for name in registered_database_names(directory)
            if same_database(real, candidate := directory / name)
        }
    except (OSError, ServiceRecordUnreadable) as exc:
        raise AmbiguousDatabasePathError(f"无法核实数据库 {real} 的硬链接原路径。") from exc
    if len(candidates) == 1:
        return candidates.pop()
    raise AmbiguousDatabasePathError(f"数据库 {real} 有硬链接，无法确定唯一的 SQLite 原路径。")
