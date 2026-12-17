"""Small installation records for user-initiated changes. No database contents are backed up or replaced."""

from __future__ import annotations

import logging
import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from aiteam.desktop import install, layout
from aiteam.desktop.layout import PackageError
from aiteam.runtime import registry
from aiteam.runtime.registry import same_database
from aiteam.services import managed_paths
from aiteam.types import DesktopOperation, DesktopRollback, DesktopSelection

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)
PREVIOUS = "program-previous.json"
PREPARED = "program-prepared.json"
OPERATION = "program-operation.json"
RETIRED = "uninstalled.json"
LOGIN = "login-service.json"


def read(root: Path, name: str, model: type[T]) -> T | None:
    seen = managed_paths.inspect(root, root / name, limit=2 * 1024 * 1024)
    if seen.kind == "absent":
        return None
    if seen.kind == "file":
        try:
            return model.model_validate_json(seen.data)
        except ValidationError:
            pass
    raise PackageError("invalid_record", f"请核对安装记录 {root / name}。")


def write(root: Path, name: str, record: BaseModel | None) -> None:
    if record is None:
        managed_paths.unlink(root, root / name, missing_ok=True)
    else:
        data = (record.model_dump_json(indent=2) + "\n").encode()
        managed_paths.write_bytes(root, root / name, data, mode=0o600)


def prior_state(root: Path, db: Path) -> DesktopRollback:
    """Snapshot the database's registered source for this operation and its rollback."""
    if read(root, RETIRED, DesktopSelection):
        raise PackageError("not_installed", "已移除桌面接入，请从安装包重新安装。")
    active = layout.selected_version(root)
    saved = registry.load(db)
    source = saved.provider if saved else None
    program = DesktopSelection(build_id=active.name)
    return DesktopRollback(program=program, database=db, clock=clock_marker(db), provider=source)


def pending(root: Path) -> DesktopOperation | None:
    change = read(root, OPERATION, DesktopOperation)
    if change and any(t.program_root != root for t in change.connections.targets):
        raise PackageError("invalid_record", "未完成的接入属于另一个程序目录。")
    return change


def clock_marker(database: Path) -> int:
    """The convention the stored times follow (storage.connection.UTC_CLOCK_MARKER), 0 when unmarked."""
    if not database.exists():
        return 0
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
            return db.execute("PRAGMA user_version").fetchone()[0]
    except sqlite3.Error as exc:
        raise PackageError("database_unavailable", "无法核对原库的时钟标记，已保留原程序。") from exc


def rollback_target(root: Path, db: Path) -> DesktopRollback:
    """The release itself says whether it knows the database's structure (program_plan)."""
    try:
        prior = read(root, PREVIOUS, DesktopRollback)
    except PackageError as exc:
        if exc.reason != "invalid_record":
            raise
        # An earlier release described the database differently, so nothing here can be compared.
        logger.warning("The rollback record is not readable: %s", exc)
        prior = None
    if not prior:
        raise PackageError("no_previous", "没有可回滚的桌面程序记录。")
    if not same_database(db, prior.database) or clock_marker(db) != prior.clock:
        raise PackageError("database_changed", "当前数据库或它的时钟标记与更新前不同，已保留当前版本和数据。")
    return prior


@contextmanager
def program_data(root: Path) -> Iterator[Path]:
    """Bind only the interactive maintenance CLI process, never a shared API request."""
    selected = install.bound_environment(root)
    database = Path(selected["AITEAM_DB_PATH"])
    previous = {key: os.environ.get(key) for key in selected}
    for key, value in previous.items():
        if value and not same_database(Path(value).expanduser().resolve(), Path(selected[key])):
            raise PackageError("db_mismatch", f"当前 {key} 与桌面安装记录不一致，未更改任何服务。")
    os.environ.update(selected)
    try:
        yield database
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
