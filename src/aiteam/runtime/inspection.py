"""Read-only service discovery. A slow health check never constitutes a free port."""

from __future__ import annotations

import os
import socket
import sys
import time
from pathlib import Path

from aiteam.api_port import read_api_port
from aiteam.paths import DEFAULT_API_PORT, DataDirMissing, api_port_file, api_url_for, is_loopback_host
from aiteam.runtime import center, identity, legacy, registry
from aiteam.runtime.readiness import answer, failure
from aiteam.runtime.registry import RuntimeConflict, local_address
from aiteam.storage import local_service
from aiteam.types import RuntimeCapability, RuntimeStatus

# How long a loopback port, closed or listening, may take to answer while the machine opens many
# connections. A probe whose "cannot tell" would abort a start or a program change gets this much.
PORT_ANSWER_SECONDS = 10
_ATTEMPT_SECONDS = 0.25  # One connection attempt, or one look at the Windows listener table.
_IDENTIFY_SECONDS = 0.5  # Naming a listener's process. On macOS this includes an lsof subprocess.


def rejected(exc: Exception, db_path: Path | None = None) -> RuntimeStatus:
    if isinstance(exc, RuntimeConflict):
        return failure(exc.reason, str(exc), db_path=exc.detail.get("db_path", str(db_path or "")),
                       state="conflict", detail=exc.detail)
    if isinstance(exc, DataDirMissing):
        return failure("missing_data_dir", str(exc))
    return failure("runtime_state_write_error", f"无法访问本机服务记录（{type(exc).__name__}）。",
                   db_path=str(db_path or ""), detail={"exception_type": type(exc).__name__})


def listening(host: str, port: int, timeout: float) -> bool | None:
    """Whether a program listens there, None when nothing answered in *timeout* seconds.

    An attempt that times out says nothing about the port, so another one follows.
    """
    if not port:
        return False
    if sys.platform == "win32" and is_loopback_host(host):
        # Winsock can retry a refused connection for two seconds. Only Windows
        # supplies the complete system listener table used here to prove absence.
        try:
            return bool(identity.listener_pids(port, timeout=min(_ATTEMPT_SECONDS, timeout)))
        except identity.UnverifiedListenersError:
            return None
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            with socket.create_connection((host, port), timeout=min(_ATTEMPT_SECONDS, remaining)):
                return True
        except ConnectionRefusedError:
            return False
        except OSError:
            time.sleep(min(0.05, remaining))
    return None


def _pending(base: RuntimeStatus, pid: int | None = None) -> RuntimeStatus:
    changes = {}
    if pid and base.pid != pid:
        changes.update(pid=pid, created_at=None)
    return failure("starting", "本机服务正在启动或等待应答。", base, state="starting", **changes)


def unanswered(status: RuntimeStatus, *, started_at: float) -> RuntimeStatus:
    owner = f"（进程 {status.pid}）" if status.pid else ""
    elapsed = time.monotonic() - started_at
    return failure(
        "api_not_answering",
        f"本机服务{owner}在运行，但 {elapsed:.2f} 秒内没有应答。没有另起服务，也没有终止它。"
        "稍后重试，持续无应答时运行 aiteam service restart 重启。",
        status, state="unavailable",
    )


def _silent_listener(base: RuntimeStatus, timeout: float) -> RuntimeStatus:
    """Wait for any confirmed API. Reassign only when *every* listener is unrelated."""
    try:
        pids = identity.listener_pids(base.port, timeout=timeout)
    except identity.UnverifiedListenersError:
        pids = set()
    verdicts = {pid: identity.classify_api_process(pid)[0] for pid in pids}
    for pid, result in verdicts.items():
        if result == identity.OURS:
            return _pending(base, pid)
    if verdicts and all(result == identity.NOT_OURS for result in verdicts.values()):
        return failure("port_occupied", f"原服务端口 {base.port} 已被其他程序占用，已有连接地址未更改。",
                       base, state="conflict")
    return failure("ownership_unknown", f"无法核实占用端口 {base.port} 的进程，未另起或终止服务。",
                   base, state="conflict")


def probe(base: RuntimeStatus, capability: RuntimeCapability, timeout: float) -> RuntimeStatus:
    """A live lock is authoritative even before a listener or a service record exists."""
    deadline = time.monotonic() + timeout
    db = Path(base.db_path)
    held = local_service.service_running(db)
    if not base.port:
        return _pending(base, local_service.service_owner(db)) if held else base
    host, port = local_address(base.url)
    # A held lock lets health use the full probe window. Without it, leave
    # time to look at the port and to identify its listener.
    result = answer(base, capability, deadline, probe_seconds=timeout if held else min(1.0, timeout / 3))
    if result is not None:
        if held and result.state == "running" and result.pid:
            owner = local_service.service_owner(db)
            if owner and result.pid != owner:
                return _pending(base, owner)
        return result
    if held or local_service.service_running(db):
        return _pending(base, local_service.service_owner(db))
    remaining = deadline - time.monotonic()
    port_budget = min(PORT_ANSWER_SECONDS, remaining - min(_IDENTIFY_SECONDS, remaining / 2))
    if listening(host, port, port_budget) is not False:
        return _silent_listener(base, deadline - time.monotonic())
    return base.model_copy(update={
        "ok": True, "pid": None, "created_at": None, "state": "paused" if base.paused else "stopped",
        "message": "本机服务已暂停。" if base.paused else "本机服务已停止。", "reason": "",
    })


def selected_address(url: str, previous: RuntimeStatus | None, saved_port: int | None,
                     default_port: int | None = None) -> str:
    return (url or (previous.url if previous else "") or api_url_for(
        saved_port or default_port or DEFAULT_API_PORT
    )).rstrip("/")


def _compatibility_port(db: Path) -> int | None:
    """An explicit migration may start outside the data root this client resolves."""
    from aiteam.data_dir_migration import PORT_FILE_NAME

    path = db.parent / PORT_FILE_NAME
    if saved := read_api_port(path):
        owner = registry.port_owner(path)
        if owner is None or registry.same_database(owner, db):
            return saved
    try:
        path = api_port_file()
    except DataDirMissing:
        return None
    saved = read_api_port(path)
    owner = registry.port_owner(path) if saved else None
    return saved if owner and registry.same_database(owner, db) else None


def preferred_url(db: Path) -> str:
    """The pinned address for a caller that did not request a particular port."""
    return destination(db, "", None).url


def destination(db: Path, url: str, default_port: int | None) -> RuntimeStatus:
    """Resolve the fixed address and manager before probing or reserving a listener."""
    previous = registry.load(db)
    managed, managed_port = center.configuration(db)
    registered = previous and previous.url
    saved = None if registered or managed_port else _compatibility_port(db)
    target = selected_address(url, previous, managed_port or saved, default_port)
    host, port = local_address(target)
    if managed_port and port != managed_port:
        raise RuntimeConflict("address_conflict", f"中心节点已登记端口 {managed_port}，与 {target} 不符。")
    if saved and port != saved:
        raise RuntimeConflict("address_conflict", f"数据库 {db} 原服务地址为 {api_url_for(saved)}，无法另启 {target}。")
    if registered and local_address(previous.url) != (host, port):
        raise RuntimeConflict("address_conflict", f"数据库 {db} 已登记服务地址 {previous.url}，无法另启 {target}。")
    base = previous or RuntimeStatus(ok=True, state="stopped", db_path=str(db))
    base.url, base.port = target, port
    base.detail["fixed"] = bool(url or registered or saved or managed_port)
    base.detail["registered"] = bool(registered)
    if managed:
        base.manager = "center"
    if base.manager in ("center", "resident") and base.state == "running":
        base.detail["restarting"] = True
    return base


def observe(db: Path, url: str, capability: RuntimeCapability, timeout: float, *,
            default_port: int | None = None) -> RuntimeStatus:
    deadline = time.monotonic() + timeout
    base = destination(db, url, default_port)
    result = probe(base, capability, deadline - time.monotonic())
    if base.detail["registered"] or result.state != "stopped" and result.reason != "port_occupied":
        return result
    # A pre-lock service might use another port. Search open handles only if
    # the first probe failed: a positive old health answer already verified its DB.
    if local_service.service_running(db):
        return _pending(base, local_service.service_owner(db))
    old_port = legacy.listening_port(db, deadline - time.monotonic())
    if old_port is None:
        return result
    if base.detail["fixed"] and old_port != base.port:
        raise RuntimeConflict("address_conflict", f"数据库 {db} 已在 {api_url_for(old_port)} 运行。")
    base.url, base.port = api_url_for(old_port), old_port
    base.detail["fixed"] = True
    return probe(base, capability, deadline - time.monotonic())


def inspect(*, url: str = "", capability: RuntimeCapability = "api", timeout: float = 2,
            db_path: Path | None = None, migration_pid: int | None = None,
            default_port: int | None = None) -> RuntimeStatus:
    """Read-only. Async callers use a worker thread for these bounded local checks."""
    started_at = time.monotonic()
    deadline = started_at + timeout
    try:
        db = registry.selected_db(db_path)
        registry.check_migration(db, migration_pid)
        manual = os.environ.get("AITEAM_API_URL") if migration_pid is None else None
        if manual:
            address = local_address(manual)
            if url and local_address(url) != address:
                raise RuntimeConflict("address_conflict", "显式 API 地址和指定的地址不同，未更改连接。")
            target = RuntimeStatus(ok=True, state="stopped", db_path=str(db), manager="external",
                                   url=manual.rstrip("/"), port=address[1])
            status = probe(target, capability, deadline - time.monotonic())
        else:
            status = observe(db, url, capability, deadline - time.monotonic(), default_port=default_port)
        return unanswered(status, started_at=started_at) if status.reason == "starting" else status
    except (RuntimeConflict, OSError) as exc:
        return rejected(exc, db_path)
