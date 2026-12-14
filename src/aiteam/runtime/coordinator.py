"""Coordinate clients around a single, database-owned service."""

from __future__ import annotations

import ast
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Literal

from aiteam.runtime import provider, registry, startup
from aiteam.runtime.inspection import (
    destination,
    failure,
    inspect,
    observe,
    preferred_url,
    rejected,
    unanswered,
)
from aiteam.runtime.registry import RuntimeConflict
from aiteam.storage import local_service
from aiteam.types import RuntimeCapability, RuntimeManager, RuntimeStatus


def _validate(url: str, migration_pid: int | None) -> None:
    if not migration_pid and os.environ.get("AITEAM_API_URL"):
        raise RuntimeConflict("manual_api_url", "已显式设置 API 连接地址，未在本机执行启停。")
    if url:
        registry.local_address(url)


def _disk_version(directory: str) -> str | None:
    """Read the installed version without executing a second copy of the package."""
    try:
        tree = ast.parse((Path(directory) / "aiteam" / "__init__.py").read_text(encoding="utf-8"))
    except (OSError, ValueError, SyntaxError):
        return None
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == "__version__" and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)):
            return node.value.value
    return None


def _upgrade_available(db: Path, live: RuntimeStatus) -> bool:
    if not live.ok or live.manager != "on_demand" or live.paused or not live.provider:
        return False
    registered = registry.load(db)
    if registered and registered.provider:
        if not provider.same(registered.provider, live.provider):
            return False
    elif not live.detail.get("legacy"):
        return False
    caller = provider.current()
    if not provider.same(caller, live.provider):
        return False
    version = _disk_version(caller.code_root)
    if not version or version == live.version:
        return False
    from aiteam.runtime import control

    return control.strictly_newer(live, caller, version)


def _upgrade(db: Path, live: RuntimeStatus, deadline: float) -> RuntimeStatus:
    from aiteam.runtime import control

    result = control.change(
        db, live, replacing=True, force=False, source_root="", dry_run=False,
        expected_pid=live.pid, expected_created_at=live.created_at, migrating=False,
        deadline=deadline, automatic=True,
    )
    if result.ok or result.detail.get("stopped"):
        return result
    # A busy user or an inconclusive preflight defers the upgrade, not the connection.
    if result.reason in {"busy_agents", "busy_status_unverified", "startup_timeout",
                         "preflight_failed", "upgrade_unverified"}:
        return live.model_copy(update={
            "reason": result.reason, "detail": result.detail,
            "message": f"{result.message} 本机服务仍在运行 {live.version}，空闲后重开会话再试。",
        })
    return result


def _inspect_until_settled(db: Path, url: str, capability: RuntimeCapability, deadline: float,
                           default_port: int | None, started_at: float) -> RuntimeStatus:
    """Waiting clients never monopolize the startup mutex while a service is busy."""
    while True:
        # Pre-binding precedes API imports. A socket in this interval has no
        # verifiable service identity yet. Let its owner finish the handoff.
        if registry.startup_in_progress(db) and not local_service.service_running(db):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeConflict("startup_timeout", "另一个进程仍在启动本机服务，请稍后重试。")
            time.sleep(min(0.08, remaining))
            continue
        current = observe(db, url, capability, deadline - time.monotonic(), default_port=default_port)
        if current.reason in {"ownership_unknown", "port_occupied"} and registry.startup_in_progress(db):
            # The other process could have reserved a listener during the probe.
            if time.monotonic() < deadline:
                continue
        restarting = current.state == "stopped" and current.detail.get("restarting")
        if current.reason != "starting" and not restarting:
            return current
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return startup.managed(current) if restarting else unanswered(current, started_at=started_at)
        time.sleep(min(0.08, remaining))


def _connect(db: Path, url: str, capability: RuntimeCapability, deadline: float, *,
             timeout: float, default_port: int | None, auto_upgrade: bool, migration_pid: int | None,
             source_root: str, wrap_command: startup.CommandWrapper | None, resume: bool = False) -> RuntimeStatus:
    while time.monotonic() < deadline:
        registry.check_migration(db, migration_pid)
        current = _inspect_until_settled(db, url, capability, deadline, default_port, deadline - timeout)
        if current.manager in ("center", "resident") and migration_pid is not None:
            return startup.managed(current)
        if current.ok and current.state == "running" and not (auto_upgrade and _upgrade_available(db, current)):
            return current
        if not current.ok and (current.reason != "port_occupied" or current.detail.get("fixed", True)):
            return current
        with registry.startup_lock(db, deadline, migration_pid=migration_pid):
            registry.check_migration(db, migration_pid)
            window = deadline - time.monotonic()
            if current.state != "running":
                if local_service.service_running(db):
                    # A service took ownership since discovery. Wait outside the mutex.
                    continue
                window = min(3, window)
            current = observe(db, url, capability, window, default_port=default_port)
            if current.reason == "starting":
                # Another launcher won the race. Wait outside the lock, then
                # decide again if its process disappeared before publication.
                continue
            if current.ok and current.state == "running" and auto_upgrade and _upgrade_available(db, current):
                return _upgrade(db, current, deadline)
            return startup.ensure_locked(
                db, current, capability=capability, deadline=deadline, fixed=current.detail.get("fixed", True),
                source_root=source_root, wrap_command=wrap_command, resume=resume,
            )
    raise RuntimeConflict("startup_timeout", "本次启动的等待时间已用完，未启动新进程。")


def ensure(*, url: str = "", capability: RuntimeCapability = "api", timeout: float = 30,
           auto_upgrade: bool = True, default_port: int | None = None, source_root: str = "",
           db_path: Path | None = None, migration_pid: int | None = None,
           wrap_command: startup.CommandWrapper | None = None) -> RuntimeStatus:
    """Connect, or start the registered installation once. A manual URL is connect-only."""
    deadline = time.monotonic() + timeout
    try:
        manual = os.environ.get("AITEAM_API_URL") if migration_pid is None else None
        if manual:
            current = inspect(url=url, capability=capability, timeout=timeout, db_path=db_path)
            if current.ok and current.state != "running":
                return failure("api_not_running", f"指定地址 {current.url} 上没有运行中的服务，未另启服务。", current)
            return current
        _validate(url, migration_pid)
        db_path = registry.selected_db(db_path)
        result = _connect(
            db_path, url, capability, deadline, timeout=timeout, default_port=default_port,
            auto_upgrade=auto_upgrade and migration_pid is None, migration_pid=migration_pid,
            source_root=source_root, wrap_command=wrap_command,
        )
    except (RuntimeConflict, OSError) as exc:
        result = rejected(exc, db_path)
    if not result.ok:
        fields = {key: result.detail[key] for key in ("exception_type", "returncode") if key in result.detail}
        startup.event("failed", result, reason=result.reason, **fields)
    elif not result.started:
        startup.event("reused", result)
    return result


def apply(action: Literal["start", "stop", "restart"], *, url: str = "", force: bool = False,
          source_root: str = "", dry_run: bool = False, expected_pid: int | None = None,
          expected_created_at: float | None = None, timeout: float = 30, db_path: Path | None = None,
          migration_pid: int | None = None, pause_on_stop: bool = True) -> RuntimeStatus:
    """Explicit lifecycle operations, including recovery when HTTP is not available."""
    from aiteam.runtime import control

    deadline = time.monotonic() + timeout
    try:
        if action not in ("start", "stop", "restart"):
            raise RuntimeConflict("unsupported_action", "不支持此服务操作。")
        _validate(url, migration_pid)
        db = registry.selected_db(db_path)
        if action == "start" and not dry_run:
            # A competing launcher may still be publishing. Use the caller's
            # full budget and wait outside the lock just as an on-demand client does.
            return _connect(db, url, "api", deadline, timeout=timeout, default_port=None,
                            auto_upgrade=False, migration_pid=migration_pid, source_root=source_root,
                            wrap_command=None, resume=True)
        with nullcontext() if dry_run else registry.startup_lock(db, deadline, migration_pid=migration_pid):
            registry.check_migration(db, migration_pid)
            if action == "restart" and dry_run:
                return control.preview_restart(db, url or preferred_url(db), source_root, deadline=deadline)
            # A stalled process still needs time for identity checks and recovery.
            probe_started = time.monotonic()
            status = observe(db, url, "api", min(2, deadline - probe_started))
            if status.manager in ("center", "resident") and (migration_pid is not None or not pause_on_stop):
                return startup.managed(status)
            if status.reason == "starting":
                status = unanswered(status, started_at=probe_started)
            if action == "start":
                return status
            return control.change(
                db, status, replacing=action == "restart", force=force, source_root=source_root,
                dry_run=dry_run, expected_pid=expected_pid, expected_created_at=expected_created_at,
                migrating=migration_pid is not None, deadline=deadline, pause_on_stop=pause_on_stop,
            )
    except (RuntimeConflict, OSError) as exc:
        return rejected(exc, db_path)


@contextmanager
def foreground_claim(url: str, manager: RuntimeManager = "foreground", *,
                     db_path: Path | None = None) -> Iterator[Callable[..., RuntimeStatus]]:
    """Authorize and reserve under the short lock. Publication belongs to the listening API."""
    _validate("", None)
    db = registry.selected_db(db_path)
    host, requested = registry.local_address(url, allow_zero=True)
    with registry.startup_lock(db, time.monotonic() + 30):
        registry.check_migration(db)
        if requested:
            prior = observe(db, url, "api", 1)
        else:
            from aiteam.runtime import legacy

            prior = destination(db, "", None)
            if local_service.service_running(db) or legacy.listening_port(db, 1):
                address = f"在 {prior.url} " if prior.url else "在"
                raise RuntimeConflict("already_running", f"数据库 {db} 已有服务{address}运行。")
            if prior.detail["fixed"]:
                raise RuntimeConflict("address_conflict", f"数据库 {db} 已登记服务地址 {prior.url}，不能另选端口。")
        if not prior.ok:
            raise RuntimeConflict(prior.reason, prior.message)
        if prior.state == "running":
            raise RuntimeConflict("already_running", f"数据库 {db} 已在 {prior.url} 运行。")
        if prior.manager in ("center", "resident") and prior.manager != manager:
            raise RuntimeConflict("managed", startup.managed(prior).message)
        if prior.paused:
            raise RuntimeConflict("paused", startup.paused(prior).message)

        def claim(actual_url: str, *, pid: int | None = None) -> RuntimeStatus:
            actual_host, port = registry.local_address(actual_url)
            if host != actual_host or requested and port != requested:
                raise RuntimeConflict("address_conflict", "监听地址与申请的本机地址不一致。")
            return RuntimeStatus(ok=True, state="starting", url=actual_url, port=port, pid=pid or os.getpid(),
                                 db_path=str(db), manager=manager)

        yield claim
