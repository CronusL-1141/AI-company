"""Coordinate a single user-managed API with the same database, address and pause record as other clients."""

from __future__ import annotations

import os
import time
from contextlib import nullcontext
from pathlib import Path

import psutil

from aiteam import runtime
from aiteam.desktop import SERVICE_START_TIMEOUT, adapters, install, layout, login_state, resident_manager, selection
from aiteam.desktop import program_state as state
from aiteam.desktop.layout import PackageError
from aiteam.runtime import control, inspection, provider, registry, restart, startup, upgrade
from aiteam.storage import local_service
from aiteam.types import DesktopLogin, RuntimeStatus


def _transition_deadline() -> float:
    """Lock and stop the previous service separately from waiting for the new one."""
    return time.monotonic() + 45


def process_gone(pid: int, birth: float) -> bool:
    try:
        process = psutil.Process(pid)
        return process.create_time() != birth or process.status() in (psutil.STATUS_DEAD, psutil.STATUS_ZOMBIE)
    except psutil.NoSuchProcess:
        return True
    except (psutil.Error, OSError):
        return False


def _wait_exit(service: RuntimeStatus, birth: float, deadline: float) -> None:
    host, port = registry.local_address(service.url)
    while time.monotonic() < deadline:
        if (process_gone(service.pid, birth) and not local_service.service_running(Path(service.db_path))
                and inspection.listening(host, port, deadline - time.monotonic()) is False):
            return
        time.sleep(0.08)
    raise PackageError("shutdown_timeout", "旧服务或端口尚未释放，未启动第二个服务。")


def inspect_for_change(db: Path, url: str = "") -> RuntimeStatus:
    """A program or login change ends when the service cannot be identified, so its port gets time to answer."""
    return runtime.inspect(db_path=db, url=url, timeout=inspection.PORT_ANSWER_SECONDS)


def require(service: RuntimeStatus) -> RuntimeStatus:
    """Accept a verified service. One of another interface generation is still identified,
    which is all that replacing it, or confirming the release just installed, takes."""
    if not service.ok and not upgrade.contract_differs(service):
        raise PackageError(service.reason or "service_unavailable", service.message or "不能确认当前服务状态。")
    return service


class _ExitWatch:
    """Notice a login job whose service keeps exiting, instead of waiting out the whole start budget.

    The manager relaunches it after a pause of several seconds, forever. One exit can have a
    passing cause, such as an address not yet released. A second one means it cannot start.
    """

    _INTERVAL = 1.0  # After each answer, which takes a process of its own on every platform.

    def __init__(self, root: Path) -> None:
        self._root = root
        self._due = time.monotonic() + self._INTERVAL
        self._running = False
        self._exits = 0

    def __call__(self) -> bool:
        if time.monotonic() < self._due:
            return False
        job = resident_manager.inspect(self._root)
        self._due = time.monotonic() + self._INTERVAL
        if job["registered"]:  # Otherwise the manager did not answer, which says nothing about the job.
            self._exits += self._running and not job["running"]
            self._running = job["running"]
        return self._exits == 2


def _check(root: Path, service: RuntimeStatus) -> str:
    """Only an absent installation can yield its registration without a switch."""
    if service.manager not in ("resident", "on_demand"):
        raise PackageError("managed", "当前服务由其他入口管理，未接管。")
    saved = registry.load(Path(service.db_path))
    target = selection.package(layout.selected_version(root))
    if service.state == "running" and not provider.same(service.provider, target):
        raise PackageError("different_provider", "当前服务由其他安装提供，请先显式切换到桌面版。")
    if saved and saved.provider and not provider.same(saved.provider, target):
        if service.state != "stopped" or not provider.removed(saved.provider):
            raise PackageError("different_provider", "本机服务已有启动来源。切换到桌面版后可以开启登录保活。")
        return f"原安装 {saved.provider.code_root} 已移除，本机服务改由桌面版提供。"
    return ""


def _put(db: Path, current: RuntimeStatus, *, enabled: bool, paused: bool) -> RuntimeStatus:
    saved = RuntimeStatus(ok=True, state="paused" if paused else "stopped",
                          manager="resident" if enabled else "on_demand", db_path=str(db),
                          url=current.url, port=current.port, paused=paused,
                          message=login_state.PAUSED if paused and enabled else "", provider=current.provider)
    registry.save(db, saved, configured_url=current.url)
    return saved


def _withdraw(root: Path, current: RuntimeStatus, deadline: float, *, dry_run: bool,
              force: bool, expected_pid: int | None, expected_created_at: float | None) -> None:
    info = login_state.manager_status(root)
    running = current.state == "running"
    db = Path(current.db_path)
    if (not control.target_verified(db, current, expected_pid=expected_pid, expected_created_at=expected_created_at,
                                    deadline=deadline) or running and not info["registered"]):
        raise PackageError("ownership_unverified", "无法确认托管进程，未执行停止。")
    if running:
        host, port = registry.local_address(current.url)
        if problem := restart.guard_idle(port, force=force, host=host, db_path=db, deadline=deadline,
                                         offline=upgrade.contract_differs(current)):
            raise PackageError(problem["error"], problem["detail"])
    if not dry_run and info["registered"]:
        resident_manager.disable(root)
        if running:
            _wait_exit(current, current.created_at, deadline)


def _activate(root: Path, reserved: RuntimeStatus, deadline: float | None = None) -> RuntimeStatus:
    # The foreground process claims the stopped record under the startup lock.
    # Our local probe must allow the interval between bind() and HTTP readiness.
    resident_manager.enable(root)
    # Desktop setup gets a fresh wait after the old service is gone. Service commands own their deadline.
    if deadline is None:
        deadline = time.monotonic() + SERVICE_START_TIMEOUT
    starting = reserved.model_copy(update={"state": "starting"})
    ready = require(startup.wait_ready(starting, "api", deadline, job_exited=_ExitWatch(root)))
    if ready.manager != "resident" or not provider.same(ready.provider, reserved.provider):
        raise PackageError("running_build_mismatch", "登录项已登记，服务未运行预期构建。")
    return ready


def _ensure_manager(root: Path, db: Path, current: RuntimeStatus, deadline: float) -> RuntimeStatus:
    login_state.manager_status(root)
    if current.state == "running" and current.manager == "on_demand":
        require(control.change(db, current, replacing=False, force=False, source_root="", dry_run=False,
                                expected_pid=current.pid, expected_created_at=current.created_at, migrating=False,
                                deadline=deadline, pause_on_stop=False))
    record = DesktopLogin(enabled=True, database=db, url=current.url)
    state.write(root, state.LOGIN, record)
    return _put(db, current, enabled=True, paused=current.paused)


def _restore_on_demand(root: Path, db: Path, previous: DesktopLogin | None,
                       before: RuntimeStatus, reservation: dict | None, deadline: float) -> None:
    """Recover a rejected opt-in only if no job or other service has taken over."""
    if before.manager != "on_demand" or resident_manager.inspect(root)["reason"] != "missing":
        return
    with registry.startup_lock(db, deadline):
        if reservation is None or registry.snapshot(db) != reservation:
            return
        observed = inspect_for_change(db, before.url)
        if not observed.ok or observed.state != "stopped":
            return
        state.write(root, state.LOGIN, previous)
        stopped = _put(db, before, enabled=False, paused=False)
        if before.state == "running":
            require(startup.ensure_locked(db, stopped, capability="api", deadline=deadline, replacing=True))


def _eligible(root: Path, db: Path, *, first: bool, enabling: bool = True) -> tuple[RuntimeStatus, str]:
    registry.check_migration(db)
    if os.environ.get("AITEAM_API_URL"):
        raise PackageError("manual_api_url", "已指定 API 连接地址，桌面版只连接现有服务。")
    if (first or enabling) and (limit := provider.desktop_limit(db)):
        raise PackageError(limit.reason, str(limit))
    current = inspect_for_change(db)
    if current.reason == "port_occupied" and not current.detail.get("fixed", True):
        from aiteam.runtime.foreground import bind_listener, listener_url

        host, _ = registry.local_address(current.url)
        with bind_listener(host, 0) as listener:
            port = listener.getsockname()[1]
        current = current.model_copy(update={"ok": True, "state": "stopped", "reason": "",
                                             "port": port, "url": listener_url(host, port)})
    if first and current.paused:
        raise PackageError("paused", "本机服务已暂停，未更改原有启动方式。")
    notice = _check(root, require(current))
    current.provider = selection.package(layout.selected_version(root))
    return current, notice


def set_enabled(root: Path, enabled: bool, *, first: bool = False, expected_pid: int | None = None,
                expected_created_at: float | None = None) -> dict:
    """Change login behavior only on explicit install or the user's request."""
    with adapters.program_lock(root), state.program_data(root) as db:
        if state.pending(root):
            raise PackageError("pending_operation", "上次程序操作尚未完成，请先运行 desktop repair。")
        previous = login_state.preference(root)
        if first and previous:
            return login_state.status(root)
        deadline = _transition_deadline()
        with registry.startup_lock(db, deadline):
            current, notice = _eligible(root, db, first=first, enabling=enabled)
            if expected_pid is not None and not control.target_verified(
                db, current, expected_pid=expected_pid, expected_created_at=expected_created_at, deadline=deadline,
            ):
                raise PackageError("ownership_unverified", "切换前服务进程已变化，未修改登录保活。")
            if not enabled:
                if first and current.state != "running":
                    _put(db, current, enabled=False, paused=current.paused)
                result = _turn_off(root, db, current, deadline)
            elif current.manager == "resident" and current.state == "running":
                return login_state.status(root)
            else:
                prepared = _ensure_manager(root, db, current, deadline)
                # The registry can retain a historical PID even after the listener stopped.
                reservation = registry.snapshot(db)
        if enabled:
            if not prepared.paused:
                try:
                    _activate(root, prepared)
                except PackageError:
                    _restore_on_demand(root, db, previous, current, reservation, _transition_deadline())
                    raise
            result = login_state.status(root)
        if notice:
            result.update(notice=notice, message=notice + result["message"])
        return result


def _turn_off(root: Path, db: Path, current: RuntimeStatus, deadline: float) -> dict:
    if current.manager == "resident":
        _withdraw(root, current, deadline, dry_run=False, force=False, expected_pid=None, expected_created_at=None)
        stopped = _put(db, current, enabled=False, paused=current.paused)
        state.write(root, state.LOGIN, DesktopLogin(enabled=False, database=db, url=current.url))
        if current.state == "running" and not provider.desktop_limit(db):
            require(startup.ensure_locked(db, stopped, capability="api", deadline=deadline, replacing=True))
    else:
        state.write(root, state.LOGIN, DesktopLogin(enabled=False, database=db, url=current.url))
    return login_state.status(root)


def initialize(root: Path, *, login: bool = True) -> dict:
    """Set up the selected database. A client-only install leaves no manager preference behind."""
    try:
        return set_enabled(root, login, first=True)
    except PackageError as exc:
        if exc.reason in {"legacy_launcher", "unregistered_source", "different_provider", "managed",
                          "manual_api_url", "paused"}:
            return login_state.unavailable(exc.reason, str(exc))
        if exc.reason not in ("manager_unavailable", "manager_command_failed"):
            raise
        # A missing manager must not prevent on-demand use of the installed program.
        with adapters.program_lock(root), state.program_data(root) as db:
            with registry.startup_lock(db, _transition_deadline()):
                if login_state.preference(root):
                    return login_state.status(root)
                current, notice = _eligible(root, db, first=True)
                if current.manager == "resident":
                    raise
                if current.state != "running":
                    _put(db, current, enabled=False, paused=current.paused)
                state.write(root, state.LOGIN, DesktopLogin(database=db, url=current.url, enabled=False,
                                                           reason=exc.reason, message=str(exc)))
            result = login_state.status(root)
            if notice:
                result.update(notice=notice, message=notice + result["message"])
            return result


def service_action(root: Path, db: Path, action: str, *, url: str = "", deadline: float,
                   dry_run: bool = False, force: bool = False, expected_pid: int | None = None,
                   expected_created_at: float | None = None) -> RuntimeStatus:
    """Caller holds the program-change lock. A manager is always withdrawn before a requested pause."""
    record = login_state.preference(root)
    if not record or not record.enabled or not registry.same_database(record.database, db):
        raise PackageError("managed", "无法确认本机服务的登录保活记录。")
    if url and registry.local_address(url) != registry.local_address(record.url):
        raise PackageError("address_conflict", "保活服务必须使用已登记的端口。")
    with nullcontext() if dry_run else registry.startup_lock(db, deadline):
        registry.check_migration(db)
        current = require(inspect_for_change(db, record.url))
        if action != "stop" and (limit := provider.desktop_limit(db)):
            raise limit
        if current.manager != "resident" or not selection.owns(root, current.provider):
            raise PackageError("managed", "当前服务与原来的登录保活记录不符。")
        if action == "restart" and current.paused:
            return startup.paused(current)
        if action == "start" and current.state == "running":
            return current
        if action != "start":
            _withdraw(root, current, deadline, dry_run=dry_run, force=force,
                      expected_pid=expected_pid, expected_created_at=expected_created_at)
        if dry_run:
            return current
        prepared = _put(db, current, enabled=True, paused=action == "stop")
    if prepared.paused:
        return prepared
    return _activate(root, prepared, deadline)


def withdraw_unready(root: Path, url: str, program: Path) -> None:
    """Take down a release that never became ready, so that another can have its address."""
    restart.stop_unready(url, program)
    record = login_state.preference(root)
    if record and record.enabled:
        resident_manager.disable(root)


def control_service(db: Path, operation: str, *, source_root: str, **options) -> RuntimeStatus:
    """Service CLI and MCP share this route. Never use a caller's arbitrary source for a registered job."""
    root = layout.user_root()
    try:
        if not root.is_dir():
            raise PackageError("managed", "无法确认本机服务的登录保活记录。")
        if source_root:
            raise PackageError("managed", "请用 desktop switch 显式切换登录保活程序的来源。")
        with nullcontext() if options.get("dry_run") else adapters.program_lock(root):
            if state.pending(root):
                raise PackageError("pending_operation", "程序切换尚未完成，请先运行 desktop repair。")
            return service_action(root, db, operation, **options)
    except PackageError as exc:
        return RuntimeStatus(ok=False, state="unavailable", reason=exc.reason, message=str(exc), db_path=str(db))


def after_change(root: Path, db: Path, before: RuntimeStatus, *, default_on: bool) -> bool:
    """Resume an opted-in job or apply the default once, when a user switches to this package."""
    record = login_state.preference(root)
    enabled = record.enabled if record else default_on and install.login_on_install(root) is not False
    if not enabled:
        return False
    deadline = _transition_deadline()
    with registry.startup_lock(db, deadline):
        registry.check_migration(db)
        current = require(inspect_for_change(db, before.url))
        saved = registry.load(db)
        if not saved or not selection.owns(root, saved.provider):
            raise PackageError("source_mismatch", "服务的启动来源已经变化，未开启登录保活。"
                               "请核对并恢复桌面版的服务登记，再运行 aiteam-app desktop repair。")
        if current.state == "running":
            if not provider.same(current.provider, saved.provider) or current.manager not in ("resident", "on_demand"):
                raise PackageError("managed", "当前运行的是其他服务，未执行停止。"
                                   "请在原入口停止该服务，再运行 aiteam-app desktop repair。")
            if current.manager == "resident":
                return True
            # The user started this version on demand before repair. Reuse the normal, verified handoff.
        else:
            current.provider = saved.provider
            current.paused = before.paused
        try:
            prepared = _ensure_manager(root, db, current, deadline)
        except PackageError as exc:
            if record or exc.reason != "manager_unavailable":
                raise
            state.write(root, state.LOGIN, DesktopLogin(enabled=False, database=db, url=current.url,
                                                       reason=exc.reason, message=str(exc)))
            return False
    if not prepared.paused:
        _activate(root, prepared)
    return True


def serve(root: Path) -> None:
    """Run the foreground API as the system manager's process. Never launch the desktop window."""
    from aiteam.runtime.foreground import serve_listener
    from aiteam.runtime.process import prepare_foreground, stderr_path

    record = login_state.preference(root)
    if not record or not record.enabled:
        raise PackageError("not_registered", "此安装未启用登录保活。")
    if not selection.owns(root, provider.current()):
        raise PackageError("different_provider", "登录项未对应本机服务的已登记来源。")
    host, port = registry.local_address(record.url)
    os.environ.pop("AITEAM_API_URL", None)
    with stderr_path().open("ab") as log:
        os.dup2(log.fileno(), 2)

    with prepare_foreground(port, host=host, manager="resident", db_path=record.database) as (listener, _, env):
        os.environ.clear()
        os.environ.update(env)
        serve_listener(listener, manager="resident")
