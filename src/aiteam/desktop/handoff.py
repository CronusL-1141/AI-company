"""Pause the one selected API for an explicit change and restore the user's original service mode."""

from __future__ import annotations

import time
from pathlib import Path

from aiteam import runtime
from aiteam.desktop import SERVICE_START_TIMEOUT, layout, resident
from aiteam.desktop.layout import PackageError
from aiteam.runtime import coordinator, provider, readiness, registry
from aiteam.types import DesktopOperation, RuntimeStatus

# The release that was started never answered, or not with its data and pages. Other reasons are a refusal
# to start it (another owner, running tasks, the system manager), which going back would meet as well.
NEVER_READY = {"child_exited", "api_not_answering", "spawn_error", "startup_timeout", "release_unusable"}

# A release that answers does both in milliseconds. This leaves room for a machine under load.
_USABLE_SECONDS = 60


def _require(status: RuntimeStatus) -> RuntimeStatus:
    if not status.ok and status.reason in {"busy_agents", "busy"}:
        raise PackageError("busy", "当前仍有任务在运行。任务结束后可继续本次操作。")
    return resident.require(status)


def inspect(database: Path) -> RuntimeStatus:
    status = _require(resident.inspect_for_change(database))
    if status.manager == "center":
        raise PackageError("managed", "这份数据库由 center 管理，请先通过原管理器处理。")
    return status.model_copy(update={"ok": True, "reason": "", "message": "", "detail": {}})


def changes_source(change: DesktopOperation) -> bool:
    previous = change.previous.provider
    return previous != change.target and not provider.same(previous, change.target)


def _active(service: RuntimeStatus) -> bool:
    return service.state == "running" or (service.manager == "resident" and not service.paused)


def needs_restart(change: DesktopOperation) -> bool:
    return changes_source(change) and _active(change.service)


def register(change: DesktopOperation) -> None:
    """Keep a temporarily stopped service paused until the host handoff finishes."""
    if not changes_source(change):
        return
    db = change.previous.database
    with registry.startup_lock(db, time.monotonic() + 30):
        registry.check_migration(db)
        if change.target and (limit := provider.desktop_limit(db, switching=True)):
            raise limit
        # Even a previously stopped service could be started by another client
        # between this registration and publication of the new host commands.
        registry.switch_provider(db, change.previous.provider, change.target, url=change.service.url,
                                 paused=change.service.paused or change.target is not None)


def stop(change: DesktopOperation, *, preview: bool = False) -> None:
    """The journal describes what to resume. Only a current observation can identify a process to stop."""
    service = change.service if preview else inspect(change.previous.database)
    if not changes_source(change) or not _active(service) or provider.same(service.provider, change.target):
        return
    saved = registry.load(change.previous.database)
    if (not saved or not provider.same(saved.provider, change.previous.provider)
            or not provider.same(service.provider, saved.provider)
            or registry.local_address(service.url) != registry.local_address(change.service.url)):
        retry = "重试" if preview else "运行 aiteam-app desktop repair"
        raise PackageError("ownership_unverified", "服务的地址或启动来源与原登记不符，未停止任何程序。"
                           f"请核对当前服务，通过原入口停止后再{retry}。")
    if service.manager == "resident":
        try:
            _require(resident.service_action(layout.user_root(), change.previous.database, "stop", url=service.url,
                                             deadline=time.monotonic() + 45, dry_run=preview, expected_pid=service.pid,
                                             expected_created_at=service.created_at))
        except PackageError as exc:
            if exc.reason == "busy_agents":
                raise PackageError("busy", "当前仍有任务在运行，任务结束后可继续本次操作。") from exc
            raise
        return
    if service.manager != "on_demand":
        raise PackageError("managed", "服务由其他入口管理，请先在原入口停止服务。")
    if not service.pid:
        raise PackageError("ownership_unverified", "无法核实原进程，未停止任何程序。")
    _require(runtime.apply("stop", db_path=change.previous.database, url=service.url, dry_run=preview,
                           expected_pid=service.pid, expected_created_at=service.created_at))


def _let_start_finish(db: Path, url: str) -> None:
    """A change that was cut off can leave its release starting, which deserves the full time to answer."""
    if runtime.inspect(db_path=db, url=url).reason == "api_not_answering":
        now = time.monotonic()
        coordinator.inspect_until_settled(db, url, "api", now + SERVICE_START_TIMEOUT, None, now)


def resume(change: DesktopOperation) -> None:
    if not changes_source(change) or change.target is None:
        return
    db, original = change.previous.database, change.service
    saved = registry.load(db)
    if not saved or not provider.same(saved.provider, change.target):
        raise PackageError("source_mismatch", "本机服务登记与本次切换目标不同，未启动服务。"
                           "请通过原入口核对并恢复目标服务的登记，再运行 aiteam-app desktop repair。")
    _let_start_finish(db, original.url)
    if change.target.kind == "desktop" and resident.after_change(
        layout.user_root(), db, original, default_on=change.action == "switch",
    ):
        return
    if not needs_restart(change):
        if not original.paused:
            with registry.startup_lock(db, time.monotonic() + 30):
                registry.check_migration(db)
                current = registry.load(db)
                if not current or not provider.same(current.provider, change.target):
                    raise PackageError("source_mismatch", "切换期间启动来源已改变，保留现有服务状态。"
                                       "请核对并恢复目标服务的登记，再运行 aiteam-app desktop repair。")
                if current.manager == "on_demand" and current.paused:
                    registry.save(db, current.model_copy(update={"state": "stopped", "paused": False}))
        return
    active = _require(resident.inspect_for_change(db, original.url))
    if active.state != "running":
        active = _require(runtime.apply("start", db_path=db, url=original.url, timeout=SERVICE_START_TIMEOUT,
                                        changing_program=True))
    if active.state != "running" or active.url != original.url or not provider.same(active.provider, change.target):
        raise PackageError("running_build_mismatch", "原地址上的服务尚未切换到指定版本，请核实并运行 desktop repair。")
    if registry.load(db).paused:
        # The launcher that lifts this change's own pause was cut off, or cannot talk to the new service.
        registry.save(db, active.model_copy(update={"paused": False}))


def confirm(change: DesktopOperation) -> None:
    """A release that answers may still be unable to read the data or to show its pages."""
    if needs_restart(change) and (problem := readiness.unusable(change.service.url, _USABLE_SECONDS)):
        raise PackageError("release_unusable", f"新版启动了，但{problem}")
