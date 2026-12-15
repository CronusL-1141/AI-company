"""Coordinate local starts and read or change a database's service selection."""

from __future__ import annotations

import json
import math
import os
import socket
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import get_args

from aiteam.api_port import loopback_address, read_api_port, write_api_port
from aiteam.atomic_write import write_text_atomically
from aiteam.database_path import AmbiguousDatabasePathError, default_db_path, resolve_database, sqlite_url
from aiteam.database_path import same_database as same_database
from aiteam.paths import API_HOST, MIGRATION_LOCK, api_port_file, migration_lock, os_data_dir, resolve_data_dir
from aiteam.storage import local_service
from aiteam.types import RuntimeManager, RuntimeProvider, RuntimeStatus


class RuntimeConflict(RuntimeError):  # noqa: N818 - public conflict type used by foreground clients
    def __init__(self, reason: str, message: str, **detail):
        super().__init__(message)
        self.reason = reason
        self.detail = detail


def local_address(url: str, *, allow_zero: bool = False) -> tuple[str, int]:
    """Lifecycle operations never follow an override to a remote API."""
    try:
        return loopback_address(url, allow_zero=allow_zero)
    except (AttributeError, TypeError, ValueError) as exc:
        raise RuntimeConflict("manual_api_url", "此地址仅供连接。只能在本机回环地址启停服务。") from exc


def selected_db(db_path: Path | None = None) -> Path:
    """Resolve relative overrides before a launcher changes its working directory."""
    path = db_path if db_path is not None else default_db_path()
    try:
        if path == Path(":memory:"):
            raise ValueError("SQLite 内存库没有可共享的本机服务地址。")
        db = resolve_database(path)
        sqlite_url(db)
    except (AmbiguousDatabasePathError, OSError, RuntimeError) as exc:
        raise RuntimeConflict("ownership_unknown", str(exc), db_path=str(path)) from exc
    except ValueError as exc:
        raise RuntimeConflict("unsupported_database_path", str(exc), db_path=str(path)) from exc
    return db


def check_migration(db: Path, migration_pid: int | None = None) -> None:
    """Only the actual process moving this database may stop it and restart it."""
    from aiteam.data_dir_migration import migration_lock_active, read_lock

    owner = read_lock(db.parent)
    owns = bool(owner and owner["pid"] == os.getpid() and owner["host"] == socket.gethostname())
    authorized = owns and migration_pid == os.getpid()
    lock = migration_lock()
    if (lock or migration_lock_active(db.parent)
            or (owns or migration_pid is not None) and not authorized):
        marker = str(lock["path"] if lock else db.parent / MIGRATION_LOCK)
        raise RuntimeConflict("data_dir_migrating", f"数据库 {db} 正在迁移或迁移进程无法核实，暂不启停。",
                              lock=marker)


def external_source(db: Path) -> Path | None:
    """A failed explicit move can return to a location outside both standard roots."""
    if resolve_data_dir().mode != "missing":
        return None
    check_migration(db, os.getpid())
    return db.parent


def _startup_path(db: Path) -> Path:
    return db.parent / "api-startup.lock"


def startup_in_progress(db: Path) -> bool:
    """The launcher may already hold a listening socket before the API has taken its lock."""
    return local_service.lock_held(_startup_path(db))


@contextmanager
def startup_lock(db: Path, deadline: float, *, migration_pid: int | None = None) -> Iterator[None]:
    """Serialize decisions by launchers, leaving the API free to publish readiness."""
    if deadline <= time.monotonic():
        raise RuntimeConflict("startup_timeout", "本次启动的等待时间已用完，未启动新进程。")
    if migration_pid is not None:
        check_migration(db, migration_pid)
    root = db.parent if migration_pid is not None else os_data_dir()
    if not root.exists() and resolve_data_dir().mode == "env":
        root.mkdir(parents=True, exist_ok=True)
    if not db.parent.exists() and os.environ.get("AITEAM_DB_PATH"):
        db.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(_startup_path(db), deadline):
        yield


@contextmanager
def file_lock(path: Path, deadline: float) -> Iterator[None]:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise RuntimeConflict("startup_timeout", "等待本机服务完成启动超时，请稍后查看服务状态。")
    with local_service.lock_file(path, patience=remaining) as fd:
        if fd is None:
            raise RuntimeConflict("startup_timeout", "等待本机服务完成启动超时，请稍后查看服务状态。")
        yield


def port_owner(port_file: Path) -> Path | None:
    """The database allowed to publish the older clients' single port file."""
    owner = port_file.with_suffix(".owner")
    try:
        key = json.loads(owner.read_text(encoding="utf-8"))
        if not isinstance(key, str) or not key or "\x00" in key:
            raise ValueError("invalid database file")
        return (owner.parent / key).resolve()
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RuntimeError) as exc:
        raise RuntimeConflict("ownership_unknown", f"无法核实旧客户端的端口归属文件 {owner}。") from exc


def _write_port_owner(db: Path, port_file: Path) -> None:
    owner = port_file.with_suffix(".owner")
    key = db.name if db.parent == owner.parent.resolve() else str(db)
    write_text_atomically(owner, json.dumps(key, ensure_ascii=False), fsync=True)


def _port_lock(port_file: Path):
    return file_lock(port_file.with_suffix(".lock"), time.monotonic() + 1)


def bind_port_file(db: Path, port_file: Path) -> bool:
    """Keep the shared compatibility port assigned to its first verified database."""
    db = selected_db(db)
    with _port_lock(port_file):
        if owner := port_owner(port_file):
            return same_database(db, owner)
        _write_port_owner(db, port_file)
        return True


def _status(db: Path, entry: dict) -> RuntimeStatus:
    published_url = entry.get("url", "")
    url = entry.get("configured_url", published_url)
    address = local_address(url) if url else None
    raw_state = entry.get("state", "paused" if entry.get("paused") is True else "stopped")
    paused = entry.get("paused", raw_state == "paused")
    pid, created_at = entry.get("pid"), entry.get("created_at")
    if (type(paused) is not bool or raw_state not in get_args(RuntimeStatus.model_fields["state"].annotation)
            or "state" in entry and paused != (raw_state == "paused")
            or pid is not None and (type(pid) is not int or pid <= 0)
            or created_at is not None and (type(created_at) not in (int, float)
                                            or not math.isfinite(created_at) or created_at <= 0)):
        raise ValueError("inconsistent runtime identity")
    if published_url != url and (not published_url or local_address(published_url) != address):
        pid, created_at = None, None
    state = raw_state if paused or pid and created_at else "stopped"
    return RuntimeStatus(ok=True, state=state, db_path=str(db), url=url, port=address[1] if address else None, pid=pid,
                         manager=entry.get("manager", "external"), paused=paused,
                         provider=entry.get("provider"), created_at=created_at)


def _record_error(db: Path, cause: Exception) -> RuntimeConflict:
    return RuntimeConflict("ownership_unknown", f"无法识别数据库 {db} 的服务记录。{cause}", db_path=str(db))


def load(db: Path) -> RuntimeStatus | None:
    """Read the previous address and selection. A healthy service needs a live probe."""
    try:
        entry = local_service.read_service_record(db)
        return None if entry is None else _status(db, entry)
    except (ValueError, local_service.ServiceRecordUnreadable) as exc:
        raise _record_error(db, exc) from exc


def snapshot(db: Path) -> dict | None:
    """Read the entry for a possible explicit management rollback."""
    try:
        entry = local_service.read_service_record(db)
        if entry is not None:
            _status(db, entry)
        return entry
    except (ValueError, local_service.ServiceRecordUnreadable) as exc:
        raise _record_error(db, exc) from exc


def defer_legacy_upgrade(db: Path, live: RuntimeStatus) -> None:
    """Retain only the verified old process's origin when pip has replaced its editable marker.

    This is evidence for one process lifetime, never an address, selection or readiness claim.
    """
    if not (live.ok and live.detail.get("legacy") and live.pid and live.created_at and live.provider
            and live.manager == "on_demand" and not live.paused):
        raise RuntimeConflict("ownership_unknown", "缺少原安装的进程身份，无法保留升级记录。")
    proof = live.model_dump(include={"pid", "created_at", "url", "provider"})

    def change(entry: dict | None) -> dict:
        if entry is not None:
            current = _status(db, entry)
            if current.paused or current.provider or current.manager in ("center", "resident"):
                raise RuntimeConflict("ownership_unknown", "启动来源已变化，未保留升级记录。")
        return {**(entry or {}), "deferred_upgrade": proof}

    try:
        local_service.update_service_record(db, change)
    except (ValueError, local_service.ServiceRecordUnreadable) as exc:
        raise _record_error(db, exc) from exc


def deferred_provider(db: Path, pid: int, started: float, url: str) -> RuntimeProvider | None:
    """A new listener at the same address must prove its own origin independently."""
    proof = (snapshot(db) or {}).get("deferred_upgrade")
    if not isinstance(proof, dict):
        return None
    if (proof.get("pid"), proof.get("created_at"), proof.get("url")) != (pid, started, url):
        return None
    try:
        return RuntimeProvider.model_validate(proof.get("provider"))
    except ValueError:
        return None


def restore(db: Path, checkpoint: dict | None) -> None:
    """Restore one entry after the failed service has stopped, under startup_lock."""
    def change(_: dict | None) -> dict | None:
        if local_service.service_running(db):
            raise RuntimeConflict("service_running", f"数据库 {db} 仍有服务在运行，无法恢复登记。")
        return checkpoint

    try:
        local_service.update_service_record(db, change)
    except (ValueError, local_service.ServiceRecordUnreadable) as exc:
        raise _record_error(db, exc) from exc


def switch_provider(db: Path, expected: RuntimeProvider | None, target: RuntimeProvider | None, *,
                    url: str, paused: bool) -> None:
    """Change a stopped database's provider inside startup_lock. A repeated journal step is safe."""
    from aiteam.runtime import provider

    address = local_address(url)
    if target is not None:
        provider.validate(target)

    def change(previous: dict | None) -> dict | None:
        saved = _status(db, previous) if previous is not None else None
        selected = saved.provider if saved else None
        if saved and (saved.manager == "center" or saved.url and local_address(saved.url) != address):
            raise RuntimeConflict("managed", "本机服务的托管方或地址发生变化，未切换启动来源。")
        if selected == target or provider.same(selected, target):
            return previous
        if selected != expected and not provider.same(selected, expected):
            raise RuntimeConflict("source_mismatch", "启动来源已被另一项操作更改，请核对服务登记。")
        if local_service.service_running(db):
            raise RuntimeConflict("service_running", "原服务尚未释放数据库，未切换启动来源。")
        entry = previous or {}
        for key in ("pid", "created_at", "running_provider", "running_manager", "deferred_upgrade", "provider"):
            entry.pop(key, None)
        entry.update(manager="on_demand", paused=paused, state="paused" if paused else "stopped",
                     configured_url=url)
        if target is not None:
            entry["provider"] = target.model_dump()
        return entry

    try:
        local_service.update_service_record(db, change)
    except (ValueError, local_service.ServiceRecordUnreadable) as exc:
        raise _record_error(db, exc) from exc


def save(db: Path, status: RuntimeStatus, *, configured_url: str | None = None) -> None:
    """Persist explicit control choices. Only the listening API can publish readiness."""
    if configured_url:
        local_address(configured_url)

    def change(previous: dict | None) -> dict:
        entry = previous if previous is not None else {}
        if previous is not None:
            _status(db, previous)
        entry.pop("deferred_upgrade", None)
        receipt = status.state == "running" and configured_url is None
        if receipt and (
            not status.pid or not status.created_at or not entry.get("url")
            or (status.pid, status.created_at) != (entry.get("pid"), entry.get("created_at"))
            or local_address(status.url) != local_address(entry["url"])
        ):
            raise RuntimeConflict("ownership_unknown", f"数据库 {db} 的服务登记已变化，未确认过期的启动结果。")
        if status.paused:
            entry["state"] = "paused"
        elif receipt:
            # A resume can clear a pause only for the listener already published by that API.
            entry["state"] = "running"
        elif status.state == "stopped" or entry.get("state") in (None, "paused"):
            entry["state"] = "stopped"
        entry.update(manager=status.manager, paused=status.paused)
        if status.provider is not None:
            entry["provider"] = status.provider.model_dump()
        if configured_url:
            entry["configured_url"] = configured_url
        elif configured_url == "":
            entry.pop("configured_url", None)
        return entry

    try:
        local_service.update_service_record(db, change)
    except (ValueError, local_service.ServiceRecordUnreadable) as exc:
        raise _record_error(db, exc) from exc


def runtime_manager() -> RuntimeManager:
    """Use the launcher's management mode when it passed a listening endpoint."""
    value = os.environ.get("AITEAM_RUNTIME_MANAGER")
    if os.environ.get("AITEAM_RUNTIME_URL") and value in get_args(RuntimeManager):
        return value
    return "external"


def publish_ready(db: Path, status: RuntimeStatus) -> int | None:
    """Publish the serving process's confirmed identity and return the prior port."""
    if local_service.service_owner(db) != os.getpid():
        raise RuntimeConflict("ownership_unknown", f"当前进程未持有数据库 {db} 的服务锁。")
    _, port = local_address(status.url)
    publisher = status.provider.model_dump() if status.provider else None

    def change(previous: dict | None) -> dict:
        entry = previous if previous is not None else {}
        if previous is not None:
            _status(db, previous)
        entry.pop("deferred_upgrade", None)
        entry.update(url=status.url, port=port, pid=os.getpid(), created_at=status.created_at,
                     running_provider=publisher, running_manager=status.manager,
                     state="paused" if entry.get("paused", False) else "running")
        entry.setdefault("manager", status.manager)
        if publisher is not None and entry.get("provider") is None:
            entry["provider"] = publisher
        return entry

    previous = local_service.update_service_record(db, change)
    return local_address(previous["url"])[1] if previous and "url" in previous else None


def publish_legacy_port(db: Path, url: str, previous_port: int | None) -> None:
    """Keep the compatibility port tied to its database and the hooks' IPv4 address."""
    host, port = local_address(url)
    if host != API_HOST:
        return
    path = api_port_file()
    with _port_lock(path):
        owner = port_owner(path)
        current = read_api_port(path)
        if owner is not None:
            if not same_database(db, owner):
                return
        else:
            if current is not None and current not in (port, previous_port):
                # An older service may have published this address for another database.
                return
            _write_port_owner(db, path)
        if current != port:
            write_api_port(port, path)


def _optional_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def snapshot_legacy_port(port_file: Path) -> tuple[str | None, str | None]:
    """Capture both compatibility files for a managed launch that may be rolled back."""
    with _port_lock(port_file):
        return _optional_text(port_file), _optional_text(port_file.with_suffix(".owner"))


def restore_legacy_port(db: Path, port_file: Path, checkpoint: tuple[str | None, str | None],
                        *, attempted_port: int) -> None:
    """Undo this database's compatibility publication after its failed launch stops."""
    with _port_lock(port_file):
        owner = port_owner(port_file)
        if owner is None or not same_database(db, owner):
            return
        if (_optional_text(port_file) != checkpoint[0] and read_api_port(port_file) != attempted_port
                or local_service.service_running(db)):
            raise RuntimeConflict("ownership_unknown", f"无法核实旧客户端端口文件 {port_file} 是否由本次发布。")
        for path, contents in zip((port_file, port_file.with_suffix(".owner")), checkpoint, strict=True):
            if contents is None:
                path.unlink(missing_ok=True)
            else:
                write_text_atomically(path, contents, fsync=True)


def _legacy_pid_is_live(pid: int, written_at: float) -> bool:
    import psutil

    try:
        process = psutil.Process(pid)
        return (process.create_time() <= written_at
                and process.status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD))
    except psutil.NoSuchProcess:
        return False
    except (OSError, psutil.Error):
        return True


def publish_legacy_pid() -> None:
    """Publish this actual listener in the temporary location read by older clients."""
    from aiteam.runtime.identity import pid_record_path, read_pid_record, write_api_pid

    with file_lock(pid_record_path().with_suffix(".pid.lock"), time.monotonic() + 1):
        try:
            pid, written_at = read_pid_record()
        except (FileNotFoundError, ValueError):
            pass
        else:
            if _legacy_pid_is_live(pid, written_at):
                return
        write_api_pid(os.getpid())


def clear_legacy_pid() -> None:
    """Remove this process's own receipt if the legacy file still names it."""
    from aiteam.runtime.identity import pid_record_path, read_pid_record

    path = pid_record_path()
    with file_lock(path.with_suffix(".pid.lock"), time.monotonic() + 1):
        try:
            pid, _ = read_pid_record()
        except (FileNotFoundError, ValueError):
            return
        if pid == os.getpid():
            path.unlink(missing_ok=True)
