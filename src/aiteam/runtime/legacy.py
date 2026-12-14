"""Discover an API that predates the per-database runtime record."""

from __future__ import annotations

import os
import site
import time
from pathlib import Path

import psutil

from aiteam.paths import API_HOST, is_loopback_host, os_data_dir
from aiteam.runtime import codex_record, identity, provider, registry
from aiteam.runtime.registry import RuntimeConflict
from aiteam.types import RuntimeProvider


def _import_root(process: psutil.Process, env: dict[str, str]) -> Path | None:
    """Resolve the old module invocation without importing code from its working directory."""
    cwd = Path(process.cwd())
    search = [] if env.get("PYTHONSAFEPATH") else [cwd]
    if pythonpath := env.get("PYTHONPATH"):
        search.extend(cwd / entry for entry in pythonpath.split(os.pathsep))
    if not env.get("PYTHONNOUSERSITE") and site.ENABLE_USER_SITE:
        search.append(Path(site.getusersitepackages()))
    search.extend(Path(entry) for entry in site.getsitepackages())
    for root in search:
        if (root / "aiteam.py").is_file() or root.is_file():
            return None  # An ambiguous shadow module or an archive must not authorize replacement.
        if (root / "aiteam" / "__init__.py").is_file():
            return root.resolve()
    return None


def _released_launch(process: psutil.Process, argv: list[str], url: str, root: Path) -> bool:
    _, port = registry.local_address(url)
    if argv[1:] == ["-m", "uvicorn", identity.API_APP, "--host", API_HOST, "--port", str(port), "--factory"]:
        log = os_data_dir() / "api-stderr.log"
        return any(item.fd in (2, -1) and registry.same_database(Path(item.path), log)
                   for item in process.open_files())
    return codex_record.verified_legacy_launch(process, argv, url, root)


def upgraded_provider(pid: int, url: str) -> RuntimeProvider | None:
    """Recognize a released stdio or Codex launch after verifying its listener and database.

    The old health response identifies neither the installation nor the launcher.
    Check the interpreter and code root before reading any launcher receipts.
    An operator's foreground uvicorn is never an upgrade candidate.
    """
    try:
        process = psutil.Process(pid)
        argv = process.cmdline()
        if not argv or (os.name == "posix" and os.getsid(pid) != pid):
            return None
        caller = provider.current()
        # Framework Python on macOS replaces argv[0] with the inner .app binary.
        # Compare running executables, and retain the launcher's distinct Python
        # prefix when the interpreter supplied it.
        if not Path(process.exe()).samefile(psutil.Process().exe()):
            return None
        env = process.environ()
        root = _import_root(process, env)
        if root is None:
            return None
        python = env.get("__PYVENV_LAUNCHER__") or argv[0]
        previous = caller.model_copy(update={"code_root": str(root), "python": python})
        if provider.same(caller, previous) and _released_launch(process, argv, url, root) and process.is_running():
            return caller
    except (OSError, ValueError, RuntimeError, psutil.Error):
        pass
    return None


def _unknown(db: Path, explanation: str) -> RuntimeConflict:
    return RuntimeConflict("ownership_unknown", explanation, db_path=str(db))


def _remaining(db: Path, deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _unknown(db, f"无法在时限内核实数据库 {db} 的服务归属。")
    return remaining


def _windows_holders(db: Path, deadline: float) -> set[int]:
    """Look for the selected database in API candidates' open handles on Windows."""
    found = set()
    for process in psutil.process_iter(["name"]):
        _remaining(db, deadline)
        name = (process.info["name"] or "").lower().removesuffix(".exe")
        if not (name.startswith("python") or name in ("uvicorn", "aiteam")):
            continue
        try:
            parent = process.ppid()
            possible_api = identity.is_api_command(process.cmdline()) or (
                identity.api_process_identity(parent) is not None and identity.is_api_worker(process, parent)
            )
            if possible_api and any(registry.same_database(db, Path(f.path)) for f in process.open_files()):
                found.add(process.pid)
        except psutil.NoSuchProcess:
            continue
        except (OSError, psutil.Error) as exc:
            raise _unknown(db, f"无法核实进程 {process.pid} 是否打开数据库 {db}。") from exc
    return found


def _holders(db: Path, deadline: float) -> set[int]:
    if os.name == "nt":
        return _windows_holders(db, deadline)
    from aiteam.data_dir_migration import find_db_holders

    evidence = find_db_holders([db], timeout=_remaining(db, deadline))
    if not evidence.ok:
        raise _unknown(db, f"无法核实数据库 {db} 的打开进程。")
    return {holder["pid"] for holder in evidence.holders}


def _port_of(pid: int) -> int | None:
    try:
        process = psutil.Process(pid)
        connections = getattr(process, "net_connections", None) or process.connections
        ports = {
            conn.laddr.port for conn in connections(kind="tcp")
            if conn.status == psutil.CONN_LISTEN and conn.laddr
            and (is_loopback_host(conn.laddr.ip) or conn.laddr.ip in ("0.0.0.0", "::"))
        }
    except (OSError, psutil.Error):
        return None
    return ports.pop() if len(ports) == 1 else None


def _holder_owner(pid: int, db: Path) -> int | None:
    verdict, _ = identity.classify_api_process(pid, held_database=db)
    if verdict == identity.OURS:
        return pid
    try:
        process = psutil.Process(pid)
        if process.status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
            return None
        if hasattr(os, "getuid") and process.uids().real != os.getuid():
            raise _unknown(db, f"其他用户的进程 {pid} 已打开数据库 {db}，无法核实服务归属。")
        if verdict == identity.NOT_OURS:
            return None
        # The reload parent holds the listening socket while one of its
        # multiprocessing children actually uses SQLite.
        parent = process.ppid()
        if identity.api_process_identity(parent) is not None and identity.is_api_worker(process, parent):
            return parent
    except psutil.NoSuchProcess:
        return None
    except (OSError, psutil.Error) as exc:
        raise _unknown(db, f"无法核实打开数据库 {db} 的进程 {pid}。") from exc
    raise _unknown(db, f"进程 {pid} 已打开数据库 {db}，无法核实服务归属。")


def _listener_pids(db: Path, port: int, deadline: float) -> set[int]:
    try:
        return identity.listener_pids(port, timeout=_remaining(db, deadline))
    except identity.UnverifiedListenersError as exc:
        raise _unknown(db, f"无法核实端口 {port} 的监听进程是否使用数据库 {db}。") from exc


def pid_on_port(db: Path, port: int, timeout: float) -> int | None:
    """Verify that the API on a known port holds the actual database open."""
    deadline = time.monotonic() + timeout
    listeners = _listener_pids(db, port, deadline)
    pid = identity.api_listener_owner(listeners)
    created_at = identity.api_process_identity(pid) if pid is not None else None
    if created_at is None or not (_holders(db, deadline) & listeners):
        return None
    if _listener_pids(db, port, deadline) != listeners or identity.api_process_identity(pid) != created_at:
        return None
    return pid


def database_holder(pid: int, db: Path, timeout: float) -> bool:
    """Verify that a live API PID or one of its controlled workers opens the database."""
    deadline = time.monotonic() + timeout
    created_at = identity.api_process_identity(pid)
    if created_at is None:
        return False
    holders = _holders(db, deadline)
    try:
        matched = pid in holders or any(
            child.pid in holders and identity.is_api_worker(child, pid)
            for child in psutil.Process(pid).children()
        )
    except psutil.NoSuchProcess:
        return False
    except (OSError, psutil.Error) as exc:
        raise _unknown(db, f"无法核实进程 {pid} 是否打开数据库 {db}。") from exc
    return matched and identity.api_process_identity(pid) == created_at


def listening_port(db: Path, timeout: float) -> int | None:
    """Find the unique proven listener when there is no per-database address yet."""
    if not db.is_file():
        return None
    deadline = time.monotonic() + min(timeout, 2.0)
    owners = {owner for pid in _holders(db, deadline) if (owner := _holder_owner(pid, db)) is not None}
    if not owners:
        return None
    if len(owners) == 1:
        pid = next(iter(owners))
        port = _port_of(pid)
        if port is not None and pid_on_port(db, port, _remaining(db, deadline)) == pid:
            return port
    raise _unknown(db, f"已有 API 打开数据库 {db}，无法核实唯一的监听地址。")
