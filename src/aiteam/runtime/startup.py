"""Start a selected API, wait for the actual listener, and verify who became ready."""

from __future__ import annotations

import errno
import time
from collections.abc import Callable
from pathlib import Path

from aiteam.api.lifecycle_diagnostics import record_lifecycle_event
from aiteam.paths import api_url_for
from aiteam.runtime import process, registry
from aiteam.runtime import provider as providers
from aiteam.runtime.inspection import failure, observe, probe, unanswered
from aiteam.storage import local_service
from aiteam.types import RuntimeCapability, RuntimeProvider, RuntimeStatus

CommandWrapper = Callable[[list[str], tuple[int, ...]], list[str]]


def event(name: str, status: RuntimeStatus, **fields) -> None:
    record_lifecycle_event("api.autostart." + name, port=status.port, target_pid=status.pid, **fields)


def managed(status: RuntimeStatus) -> RuntimeStatus:
    manager = "center 的 launchd" if status.manager == "center" else "登录保活"
    return failure("managed", f"本机服务由{manager}管理。请通过原管理器恢复，未另启服务。", status)


def paused(status: RuntimeStatus) -> RuntimeStatus:
    return failure("paused", "本机服务已暂停。运行 aiteam service start 恢复。", status, state="paused")


def _preflight_mcp(db: Path, target: RuntimeProvider, deadline: float) -> str:
    from aiteam.mcp.http_headers import mcp_installation_error

    return mcp_installation_error(
        target.python, process.working_directory(target), process.child_env(db, provider=target),
        timeout=max(0.01, min(15, deadline - time.monotonic())),
    )


def wait_ready(pending: RuntimeStatus, capability: RuntimeCapability, deadline: float,
               child: process.ServiceProcess | None = None, *,
               job_exited: Callable[[], bool] = lambda: False) -> RuntimeStatus:
    """Wait for a child or a supervising manager. Only the serving API publishes."""
    db = Path(pending.db_path)
    started_at = time.monotonic()
    while True:
        # The child can exit during the final probe. Preserve its exit code even at the deadline.
        exited = child is not None and not child.running()
        if exited and not local_service.service_running(db):
            returncode = child.release()
            return failure("child_exited", f"本机服务启动失败（退出码 {returncode}），请检查 api-stderr.log。",
                           pending, state="unavailable", detail={"returncode": returncode})
        if job_exited():
            return failure("child_exited", "登录保活启动的服务反复退出，请检查 api-stderr.log。",
                           pending, state="unavailable")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return unanswered(pending, started_at=started_at)
        if child is None or exited:
            address = pending.url if pending.detail.get("fixed", True) else ""
            current = observe(db, address, capability, remaining, default_port=pending.port)
        else:
            current = probe(pending, capability, remaining)
        if current.state == "running" or current.reason in (
            "db_mismatch", "contract_mismatch", "contract_unverified", "capability_missing",
            "address_conflict", "port_occupied",
        ):
            return current
        time.sleep(max(0, min(0.08, deadline - time.monotonic())))


def _launch(db: Path, status: RuntimeStatus, target: RuntimeProvider, capability: RuntimeCapability,
            deadline: float, *, alternate: bool, wrap_command: CommandWrapper | None) -> RuntimeStatus:
    host, port = registry.local_address(status.url)
    event("spawn_attempt", status)
    try:
        child = process.spawn(0 if alternate else port, db_path=db, host=host, provider=target,
                              wrap_command=wrap_command)
    except OSError as exc:
        if exc.errno in (errno.EADDRINUSE, 10048):
            # Another launcher may have reserved the socket between discovery and bind.
            return wait_ready(status, capability, deadline)
        return failure("spawn_error", f"无法启动本机服务（{type(exc).__name__}）。", status,
                       state="unavailable", detail={"exception_type": type(exc).__name__})
    pending = status.model_copy(update={
        "ok": True, "state": "starting", "paused": False, "manager": "on_demand", "reason": "",
        "pid": child.pid, "created_at": None, "message": "", "provider": target,
        "port": child.port if alternate else port, "url": api_url_for(child.port) if alternate else status.url,
    })
    event("spawned", pending)
    try:
        live = wait_ready(pending, capability, deadline, child)
        if not live.ok:
            return live
        if live.pid != child.pid or not child.running():
            # A competing, verified API won the service lock. This client never owns it.
            return live
    finally:
        child.release()
    if not providers.same(live.provider, target):
        return failure("source_mismatch", "应答服务的安装与选定来源不同，未变更启动来源。", live)
    if local_service.service_owner(db) != child.pid:
        return failure("ownership_unknown", "服务已应答，但未核实它仍持有本库的服务锁。", live)
    live.started = True
    return live


def ensure_locked(db: Path, status: RuntimeStatus, *, capability: RuntimeCapability, deadline: float,
                  fixed: bool = True, source_root: str = "", resume: bool = False, replacing: bool = False,
                  provider: RuntimeProvider | None = None, expected_version: str = "",
                  wrap_command: CommandWrapper | None = None) -> RuntimeStatus:
    """The caller serializes startup. An occupied unregistered default is the only alternate."""
    if status.state == "running":
        return status
    if status.paused and not resume:
        return paused(status)
    if status.manager in ("center", "resident"):
        return managed(status)
    alternate = status.reason == "port_occupied" and not fixed and not replacing
    if not status.ok and not alternate:
        return status
    if local_service.service_running(db):
        return wait_ready(status, capability, deadline)
    target = provider or providers.select(db, source_root)
    if capability == "mcp" and (problem := _preflight_mcp(db, target, deadline)):
        return failure("mcp_unavailable", problem, status)
    if time.monotonic() >= deadline:
        return failure("startup_timeout", "本次启动的等待时间已用完，未启动新进程。", status)
    result = _launch(db, status, target, capability, deadline, alternate=alternate, wrap_command=wrap_command)
    if result.ok and expected_version and result.version != expected_version:
        return failure("version_mismatch", f"本机服务运行 {result.version}，与预检的 {expected_version} 不符。", result)
    if result.ok and result.started:
        # Explicit replacement confirms the new selection after the control layer's checks.
        if not replacing:
            registry.save(db, result)
            if not source_root and status.provider and not providers.same(status.provider, target):
                result.message = (f"原安装 {status.provider.code_root} 已移除，"
                                  f"现在由 {target.code_root} 提供本机服务（{result.version}）。")
        event("ready", result)
    return result
