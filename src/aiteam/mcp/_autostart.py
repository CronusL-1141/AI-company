"""FastAPI auto-start, PID management, and port/health utilities.

Handles automatic starting of the FastAPI subprocess when the MCP server
launches, including version-aware restart, stale process cleanup, and
cross-platform port management.
"""

from __future__ import annotations

import atexit
import errno
import logging
import os
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time
from typing import NamedTuple

from aiteam.api.lifecycle_diagnostics import record_lifecycle_event as _record_event
from aiteam.api_port import read_api_port
from aiteam.mcp._base import api_health_version
from aiteam.mcp._listeners import UnverifiedListenersError, listener_pids
from aiteam.paths import (
    API_HOST,
    DEFAULT_API_PORT,
    DataDirMissing,
    api_port_file,
    api_url_for,
    migration_lock,
    os_data_dir,
)
from aiteam.session_env import scrub_session_env

try:
    import psutil
except ImportError:
    psutil = None

logger = logging.getLogger(__name__)

# The startup logs and the port file live in the OS data directory, resolved
# when used (aiteam.paths): never at import, and never created here. With no
# data directory every write below fails like a missing file and nothing starts.
_DEFAULT_PORT = DEFAULT_API_PORT


def _debug_log_dir() -> str:
    """The OS data directory; DataDirMissing (a FileNotFoundError) when there is none."""
    return str(os_data_dir())


def _debug_log_file() -> str:
    """Debug log file for MCP/API startup diagnostics."""
    return os.path.join(_debug_log_dir(), "mcp-debug.log")


def _port_file() -> str:
    """Port file, shared across all MCP sessions so they know which port the API is on."""
    return str(api_port_file())


def _api_stderr_log() -> str:
    """API subprocess stderr sink.

    A file, deliberately NOT a PIPE: nothing drains the pipe after startup, so
    accumulated tracebacks would eventually fill the ~64KB buffer and block
    uvicorn's stderr writes, freezing the entire API (audit H22).
    """
    return os.path.join(_debug_log_dir(), "api-stderr.log")


def _debug_log(message: str) -> None:
    """Append timestamped message to debug log for post-mortem diagnostics."""
    try:
        with open(_debug_log_file(), "a", encoding="utf-8") as f:
            ts = time.strftime("%Y-%m-%d %H:%M:%S")
            f.write(f"[{ts}] {message}\n")
    except OSError:
        pass


_api_process: subprocess.Popen | None = None
_PID_FILE = os.path.join(tempfile.gettempdir(), "aiteam-api.pid")


# ============================================================
# Port file management
# ============================================================


def _find_free_port() -> int:
    """Find an available port by binding to port 0 and letting the OS assign one."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _registered_api_port() -> int | None:
    """The address this database's API was given (the port file); None when it never had one."""
    try:
        return read_api_port(_port_file())
    except DataDirMissing:
        return None


def _get_api_port() -> int:
    """The port the managed API is on: the port file's (aiteam.api_port), else the default port."""
    return _registered_api_port() or _DEFAULT_PORT


def _save_api_port(port: int) -> None:
    """Write port to port file so all sessions share the same API URL."""
    with open(_port_file(), "w") as f:
        f.write(str(port))


# ============================================================
# Port / health checks
# ============================================================


def _is_port_open(host: str = API_HOST, port: int = _DEFAULT_PORT) -> bool:
    """Check if the specified port is already listening."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        return s.connect_ex((host, port)) == 0


def _is_api_healthy_on_port(port: int, timeout: float = 3.0) -> bool:
    """Return True only when /api/health on the given port responds successfully."""
    return _get_running_api_version_on_port(port, timeout=timeout) is not None


def _get_running_api_version_on_port(port: int, timeout: float = 2.0) -> str | None:
    """The version the API on *port* reports on /api/health, or None (api_health_version)."""
    return api_health_version(api_url_for(port), timeout)


def _is_api_healthy(timeout: float = 3.0) -> bool:
    """Return True only when /api/health responds on the current saved port."""
    return _is_api_healthy_on_port(_get_api_port(), timeout=timeout)


def _get_running_api_version(timeout: float = 2.0) -> str | None:
    """Query /api/health on the current saved port and return version string, or None."""
    return _get_running_api_version_on_port(_get_api_port(), timeout=timeout)


# ============================================================
# PID file management
# ============================================================


def _read_pid_file() -> int | None:
    """Read PID from file and verify the process is alive. Returns None if missing/invalid/dead."""
    try:
        with open(_PID_FILE) as handle:
            pid = int(handle.read().strip())
            recorded_at = os.fstat(handle.fileno()).st_mtime
        identity = _api_process_identity(pid)
        if identity is None or identity > recorded_at:
            return None
        _debug_log(f"PID file: process {pid} alive")
        return pid
    except (FileNotFoundError, ValueError, ProcessLookupError, PermissionError, OSError, SystemError) as exc:
        # OSError/SystemError on Windows when process doesn't exist (WinError 87)
        _debug_log(f"PID file: stale/missing ({type(exc).__name__}: {exc})")
        return None


def _write_pid_file(pid: int, *, lock_held: bool = False) -> None:
    if pid <= 0:
        raise ValueError("PID must be positive")
    lock_fd = None if lock_held else _acquire_startup_lock()
    if not lock_held and lock_fd is None:
        raise OSError("API startup lock is busy")
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=".aiteam-pid-", dir=os.path.dirname(_PID_FILE))
        with os.fdopen(fd, "w") as handle:
            handle.write(str(pid))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, _PID_FILE)
    finally:
        try:
            if temporary is not None:
                os.unlink(temporary)
        except OSError:
            pass
        if lock_fd is not None:
            _release_startup_lock(lock_fd)


def _process_exists(pid: int) -> bool | None:
    """Return False for confirmed absence or death; permissions mean unknown."""
    if pid <= 0:
        return None
    if psutil is not None:
        try:
            return psutil.Process(pid).status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)
        except psutil.NoSuchProcess:
            return False
        except (psutil.Error, OSError):
            return None
    if os.name != "posix":
        return None
    try:
        os.kill(pid, 0)
        result = subprocess.run(
            ["/bin/ps", "-p", str(pid), "-o", "stat="],
            capture_output=True, text=True, timeout=3, check=True,
        )
        status = result.stdout.strip()
        return not status.startswith(("Z", "X")) if status else None
    except ProcessLookupError:
        return False
    except (OSError, subprocess.SubprocessError):
        return None


_API_APP = "aiteam.api.app:create_app"


def _program_name(arg: str) -> str:
    name = os.path.basename(arg).lower()
    return name.removesuffix(".exe").removesuffix("-script.py")


def _is_api_command(args: list[str]) -> bool:
    """Match the API entry points, not arbitrary command-line substrings.

    Accepted: uvicorn run as ``python -m uvicorn``, as its console script
    (``uvicorn`` or ``python .../uvicorn``) with the app as any later argument,
    so --reload/--workers may sit on either side; and ``aiteam up`` (console
    script, ``python -m aiteam`` or ``python -m aiteam.cli.app``), which runs
    uvicorn in-process. Reload and worker children run multiprocessing's
    spawn_main and are not matched here; _api_listener_owner accounts for them.
    """
    if args[1:3] == ["-m", "uvicorn"]:
        return _API_APP in args[3:]
    if args[1:3] in (["-m", "aiteam"], ["-m", "aiteam.cli.app"]):
        return args[3:4] == ["up"]
    for index in (0, 1):
        if index >= len(args):
            break
        program = _program_name(args[index])
        if program == "uvicorn":
            return _API_APP in args[index + 1:]
        if program == "aiteam":
            return args[index + 1:index + 2] == ["up"]
    return False


# Identity verdicts, the one judgment steps 4 and 5 and every signal go by. _OURS:
# a launch form of the API (_is_api_command). _NOT_OURS needs evidence that the
# process is no API: gone, a zombie, another user's, or a readable command that
# _may_run_api clears. What could not be inspected, or may still run the API in a
# form the launch list misses, is _UNKNOWN: left as it is, never worked around.
_OURS, _NOT_OURS, _UNKNOWN = "ours", "not_ours", "unknown"


def _may_run_api(command: str) -> bool:
    """Whether a command outside the launch forms may still run the API: it names the
    OS (``python -u -m uvicorn aiteam...``, a launcher of its own), or it is a
    multiprocessing worker, which an API started with --reload or --workers runs and
    can leave behind its main."""
    return "aiteam" in command.lower() or "--multiprocessing-fork" in command


def _classify_api_process_from_ps(pid: int) -> tuple[str, float | None]:
    """Read owner, state, birth time and command without optional dependencies."""
    if os.name != "posix":
        return _UNKNOWN, None
    exists = _process_exists(pid)
    if exists is not True:
        return (_NOT_OURS if exists is False else _UNKNOWN), None
    try:
        result = subprocess.run(
            ["/bin/ps", "-ww", "-p", str(pid), "-o", "uid=,stat=,lstart=,command="],
            capture_output=True, text=True, timeout=3, check=True,
            env={**os.environ, "LC_ALL": "C"},
        )
        fields = result.stdout.strip().split(None, 7)
        if len(fields) != 8:
            return _UNKNOWN, None
        if int(fields[0]) != os.getuid() or fields[1].startswith(("Z", "X")):
            return _NOT_OURS, None
        command = fields[7]
        try:
            matched = _is_api_command(shlex.split(command))
        except ValueError:
            matched = False
        if not matched:
            # ps joins argv with spaces, so an interpreter path containing a space
            # can hide a real API from the split; the whole line is read instead.
            return (_UNKNOWN if _may_run_api(command) else _NOT_OURS), None
        return _OURS, time.mktime(time.strptime(" ".join(fields[2:7]), "%a %b %d %H:%M:%S %Y"))
    except (OSError, ValueError, subprocess.SubprocessError):
        return _UNKNOWN, None


def _classify_api_process(pid: int) -> tuple[str, float | None]:
    """Return (verdict, creation time); the time is set only for _OURS."""
    if pid <= 0:
        return _UNKNOWN, None
    if psutil is None:
        return _classify_api_process_from_ps(pid)
    try:
        process = psutil.Process(pid)
        if process.status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
            return _NOT_OURS, None
        if hasattr(os, "getuid") and process.uids().real != os.getuid():
            return _NOT_OURS, None
        args = process.cmdline()
        if not args:
            return _UNKNOWN, None
        if not _is_api_command(args):
            return (_UNKNOWN if _may_run_api(" ".join(args)) else _NOT_OURS), None
        return _OURS, process.create_time()
    except psutil.NoSuchProcess:
        return _NOT_OURS, None
    except (psutil.Error, OSError, ValueError):
        return _UNKNOWN, None


def _api_process_identity(pid: int) -> float | None:
    """Return creation time only for a live API process owned by this user."""
    verdict, created = _classify_api_process(pid)
    return created if verdict == _OURS else None


def _api_listener_owner(listeners: set[int]) -> int | None:
    """Return the process that owns the API listeners, or None when ambiguous.

    A single listener is returned as is; callers still verify its identity.
    With --reload or --workers the main process and its spawned children all
    hold the listening socket: accept that only when exactly one listener is
    an API process and every other listener is its direct child.
    """
    if len(listeners) == 1:
        return next(iter(listeners))
    if psutil is None:
        return None
    mains = [pid for pid in listeners if _api_process_identity(pid) is not None]
    if len(mains) != 1:
        return None
    try:
        if any(psutil.Process(pid).ppid() != mains[0] for pid in listeners - {mains[0]}):
            return None
    except (psutil.Error, OSError):
        return None
    return mains[0]


def _listener_pids(port: int) -> set[int]:
    """Every process holding a loopback/wildcard listener on *port* (see
    aiteam.mcp._listeners); a --reload or --workers main shares its listener
    with its children, and the callers judge ownership over all of them.

    Raises UnverifiedListenersError when some holder cannot be seen: the port's
    processes are then left alone.
    """
    if psutil is None:
        return set()
    return listener_pids(port)


def _reconcile_api_pid(port: int, *, lock_held: bool = False) -> int | None:
    """Adopt a verified healthy listener, or leave all shared state untouched."""
    if psutil is None or not 0 < port < 65536:
        return None
    lock_fd = None if lock_held else _acquire_startup_lock()
    if not lock_held and lock_fd is None:
        return None
    try:
        if port != _get_api_port():
            return None
        global _api_process
        if _api_process is not None and _api_process.poll() is not None:
            _api_process = None
        candidates = _listener_pids(port)
        pid = _api_listener_owner(candidates)
        if pid is None:
            return None
        created = _api_process_identity(pid)
        if created is None or not _is_api_healthy_on_port(port, timeout=2):
            return None
        if (_listener_pids(port) != candidates or _api_process_identity(pid) != created
                or port != _get_api_port()):
            return None
        if _read_pid_file() != pid:
            _write_pid_file(pid, lock_held=True)
        return pid
    except (OSError, psutil.Error, UnverifiedListenersError):
        return None
    finally:
        if lock_fd is not None:
            _release_startup_lock(lock_fd)


def _remove_owned_pid_file(pid: int) -> None:
    """Caller holds the startup lock; never remove a successor's record."""
    try:
        with open(_PID_FILE) as handle:
            recorded_pid = int(handle.read().strip())
        if recorded_pid == pid and psutil is not None:
            try:
                process = psutil.Process(pid)
                if process.status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
                    return
            except psutil.NoSuchProcess:
                pass
            except psutil.Error:
                return
            os.unlink(_PID_FILE)
    except (OSError, ValueError):
        pass


def _cleanup_api() -> None:
    """MCP 退出时的收尾——保留共享 API 守护进程，只清理已死子进程的残留。

    API 是跨会话共享守护进程（端口文件发现 + adopt 语义）：启动方会话先退出时
    绝不能把其它活跃会话正在用的 API 拉闸（审计 M56 —— 旧实现无条件 terminate
    并删 PID 文件，杀掉被 adopt 的实例还破坏其余会话的发现链）。健康的 API 刻意
    留给后续会话；真正的停止入口是版本升级换新 / os_restart_api / 卸载脚本。
    """
    global _api_process
    proc = _api_process
    _api_process = None
    if proc is None:
        return
    if proc.poll() is not None:
        _record_event("api.autostart.child_exited", target_pid=proc.pid, returncode=proc.returncode)
        # 子进程已死：清掉指向死 PID 的文件，避免下个会话对着尸体探活 15s。
        lock_fd = _acquire_startup_lock()
        if lock_fd is not None:
            try:
                _remove_owned_pid_file(proc.pid)
            finally:
                _release_startup_lock(lock_fd)
    else:
        _record_event("api.autostart.retained", target_pid=proc.pid, reason="mcp_exit_shared_api_retained")


# ============================================================
# Port occupant management
# ============================================================


def _pid_is_aiteam_api(pid: int) -> bool:
    """Kill 前验明正身：该 PID 是否真的是我们的 uvicorn/aiteam API 进程。

    PID 文件残留 + 操作系统 PID 复用会让「按存 PID 杀」误伤无辜进程（审计
    M55）；端口占用与健康检查之间也存在重绑竞态窗口。校验失败/不确定一律按
    「不是我们的」处理——宁可不杀（后续流程会自选空闲端口或留给用户处置）。
    """
    # The ps fallback has only second-resolution birth time: reuse is safe,
    # but destructive recovery requires the full process identity provider.
    return psutil is not None and _api_process_identity(pid) is not None


# Grace between SIGTERM and SIGKILL: the budget os_restart_api gives the old
# process. The API's SIGTERM exit (lifespan shutdown, lease release on a
# bounded lock wait) stays well inside it: 4.3s measured under a held lock.
_TERMINATE_GRACE_SECONDS = 10.0
# Grace for workers a hung main never stopped: covers the same measured exit.
_WORKER_GRACE_SECONDS = 5.0


def _pin_api_family(main_pid: int, listeners: set[int]) -> list | None:
    """Handles for a verified API process and its workers, or None.

    Workers are direct children that listen on the API port or run as
    multiprocessing spawn children (--reload / --workers). The handles are
    taken before the identity check and carry the creation time, so a PID
    reused afterwards is never signalled: psutil compares it before every signal.
    """
    if psutil is None:
        return None
    try:
        main = psutil.Process(main_pid)
        children = main.children()
    except psutil.Error:
        return None
    if not _pid_is_aiteam_api(main_pid):
        return None
    family = [main]
    for child in children:
        try:
            if child.pid in listeners or "--multiprocessing-fork" in child.cmdline():
                family.append(child)
        except psutil.Error:
            continue
    return family


def _recheck_before_signal(family: list, listeners: set[int], port: int) -> str | None:
    """Why a pinned family may no longer be signalled, or None when it may.

    Re-read right before the signal: the port's listeners are still the ones
    the family was pinned from, the main is still the same API process (its
    handle refuses a reused PID), and every live worker is still its child.
    """
    try:
        if _listener_pids(port) != listeners:
            return "listeners_changed"
    except UnverifiedListenersError:
        return "listeners_unverified"
    main = family[0]
    try:
        if not (main.is_running() and _pid_is_aiteam_api(main.pid)):
            return "identity_changed"
        if any(_left_parent(worker, main.pid) for worker in family[1:]):
            return "workers_changed"
    except psutil.Error:
        return "identity_changed"
    return None


def _left_parent(worker, main_pid: int) -> bool:
    """A live worker no longer a child of *main_pid*; one that exited signals nothing."""
    try:
        return worker.is_running() and worker.ppid() != main_pid
    except psutil.NoSuchProcess:
        return False


def _family_alive(family: list) -> list:
    alive = []
    for process in family:
        try:
            # A zombie holds no port and never exits by itself.
            if process.is_running() and process.status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
                alive.append(process)
        except psutil.NoSuchProcess:
            pass
        except psutil.Error:
            alive.append(process)
    return alive


def _signal_members(members: list, *, kill: bool, reason: str, port: int | None) -> None:
    signum = signal.SIGKILL if kill else signal.SIGTERM
    for process in members:
        _record_event(
            "api.termination.requested", target_pid=process.pid, port=port,
            reason=reason, signal=signum.name, signal_number=int(signum),
        )
        try:
            if kill:
                process.kill()
            else:
                process.terminate()
        except psutil.NoSuchProcess:
            pass
        except psutil.Error as exc:
            logger.warning("Failed to signal API process PID=%s: %s", process.pid, exc)


def _wait_members(members: list, seconds: float) -> list:
    """Poll until *members* are gone or *seconds* pass; return those still alive."""
    alive = _family_alive(members)
    # Counted polls rather than a deadline: termination must end even under a
    # frozen or mocked clock.
    for _ in range(int(seconds / 0.1)):
        if not alive:
            break
        time.sleep(0.1)
        alive = _family_alive(alive)
    return alive


def _terminate_api_family(family: list, *, reason: str, port: int | None = None) -> None:
    """SIGTERM the API process, allow the exit grace, then SIGKILL what is left.

    SIGTERM lets the API run its own exit (lease release); a --reload or
    --workers main process stops its workers. A main still alive after the
    grace is killed. Workers still alive were never told to stop (a hung or
    vanished main forwards nothing), so they get their own SIGTERM and
    _WORKER_GRACE_SECONDS for their exit before SIGKILL.
    """
    main = family[0]
    _signal_members([main], kill=False, reason=reason, port=port)
    alive = _wait_members(family, _TERMINATE_GRACE_SECONDS)
    if not alive:
        return
    escalation = f"{reason}_escalation"
    _signal_members([process for process in alive if process is main], kill=True, reason=escalation, port=port)
    workers = [process for process in alive if process is not main]
    if workers:
        _signal_members(workers, kill=False, reason=escalation, port=port)
        _signal_members(_wait_members(workers, _WORKER_GRACE_SECONDS), kill=True, reason=escalation, port=port)
    _wait_members(alive, 3.0)


def _is_orphaned_worker(pid: int) -> bool:
    """A multiprocessing worker of ours whose parent is no API process any more."""
    try:
        process = psutil.Process(pid)
        if hasattr(os, "getuid") and process.uids().real != os.getuid():
            return False
        if "--multiprocessing-fork" not in process.cmdline():
            return False
        parent = process.parent()
        return parent is None or _api_process_identity(parent.pid) is None
    except (psutil.Error, OSError):
        return False


def _kill_port_occupant(port: int = 8000, *, keep_version: str | None = None) -> str | None:
    """Kill whichever process is listening on *port*.

    With *keep_version*, the API is left alone unless it still answers with
    another version once its process is identified (_kept_by_version): a
    concurrent session may have replaced it since the caller looked.

    Returns "terminated", the reason it was left alone, or None when no
    listener was found.

    Uses platform-appropriate tools:
    - Windows: ``netstat`` + ``taskkill``
    - Unix/macOS: _stop_port_api (_listener_pids, then _terminate_api_family:
      SIGTERM, grace, SIGKILL over the API process and its workers)
    """
    pid: int | None = None
    if sys.platform == "win32":
        try:
            out = subprocess.check_output(
                ["netstat", "-ano", "-p", "TCP"],
                text=True,
                stderr=subprocess.DEVNULL,
            )
            for line in out.splitlines():
                if f":{port} " in line and "LISTENING" in line:
                    pid = int(line.split()[-1])
                    break
            if pid and not _pid_is_aiteam_api(pid):
                _record_event(
                    "api.termination.skipped", target_pid=pid, port=port, reason="ownership_unverified",
                )
                logger.warning(
                    "Port %s occupant PID=%s is not an aiteam API — refusing to kill (M55)",
                    port,
                    pid,
                )
                return "ownership_unverified"
            elif pid:
                kept = _kept_by_version(port, keep_version, pid)
                if kept:
                    return kept
                _record_event(
                    "api.termination.requested", target_pid=pid, port=port,
                    reason="stale_port_occupant", signal="TerminateProcess", mechanism="taskkill_force",
                )
                subprocess.call(
                    ["taskkill", "/F", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                logger.info("Killed stale API process PID=%s (Windows)", pid)
                return "terminated"
        except Exception as exc:
            logger.warning("Failed to kill stale process on Windows: %s", exc)
        return None
    # Listeners only: fuser and lsof -ti also list clients connected to the port.
    return _stop_port_api(port, keep_version)


def _stop_port_api(port: int, keep_version: str | None) -> str | None:
    """The POSIX side of _kill_port_occupant: stop the verified API family
    listening on *port*, re-checked right before the signal."""
    try:
        listeners = _listener_pids(port)
    except UnverifiedListenersError as exc:
        return _skip_termination(port, "listeners_unverified", detail=exc.reason, listener_pids=sorted(exc.pids))
    if not listeners:
        logger.warning("Could not determine PID for port %s - unable to kill stale process", port)
        return None
    pid = _api_listener_owner(listeners)
    family = _pin_api_family(pid, listeners) if pid else None
    if family is None:
        # Workers whose API main died keep serving; nothing proves them ours.
        orphaned = all(_is_orphaned_worker(listener) for listener in listeners)
        return _skip_termination(port, "orphaned_workers" if orphaned else "ownership_unverified",
                                 target_pid=pid, listener_pids=sorted(listeners))
    kept = _kept_by_version(port, keep_version, pid)
    if kept:
        return kept
    skipped = _recheck_before_signal(family, listeners, port)
    if skipped:
        return _skip_termination(port, skipped, target_pid=pid, listener_pids=sorted(listeners))
    _terminate_api_family(family, reason="stale_port_occupant", port=port)
    return "terminated"


def _kept_by_version(port: int, keep_version: str | None, pid: int) -> str | None:
    """Why the API process *pid* on *port* stays although the caller replaces stale
    versions: it answers with *keep_version* now (a concurrent session replaced it),
    or it does not answer, which never ends an API (design 4.11). None when it answers
    with another version, or the caller keeps none."""
    if keep_version is None:
        return None
    running_version = _get_running_api_version_on_port(port, timeout=2)
    if running_version not in (None, keep_version):
        return None
    skipped = "replaced_concurrently" if running_version else "not_answering"
    _record_event("api.termination.skipped", target_pid=pid, port=port, reason=skipped)
    logger.info("API on port %s is no longer a stale version; leaving it", port)
    return skipped


def _skip_termination(port: int, reason: str, **fields) -> str:
    """Record and log why the port's listeners are left running (M55); return the reason."""
    _record_event("api.termination.skipped", port=port, reason=reason, **fields)
    logger.warning("Port %s listeners are not a verifiable aiteam API (%s) - refusing to kill (M55)", port, reason)
    return reason


# ============================================================
# Main auto-start entry point
# ============================================================


_STARTUP_LOCK_FILE = os.path.join(tempfile.gettempdir(), "aiteam-api-startup.lock")


_STARTUP_LOCK_MAX_AGE = 60  # seconds — locks older than this are stale


def _acquire_startup_lock() -> int | None:
    """Atomically create a startup lock file. Returns the fd on success, None if already locked.

    Uses O_CREAT | O_EXCL for atomic creation so only one MCP session can enter the
    startup sequence at a time. The caller must call _release_startup_lock(fd) when done.

    An aged lock is reclaimed only after its owner is confirmed absent.
    """
    try:
        fd = os.open(_STARTUP_LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        return fd
    except (FileExistsError, OSError):
        # Lock exists — check if it's stale (older than max age)
        try:
            lock_age = time.time() - os.path.getmtime(_STARTUP_LOCK_FILE)
            if lock_age > _STARTUP_LOCK_MAX_AGE:
                # Age alone cannot establish abandonment during a slow startup.
                try:
                    with open(_STARTUP_LOCK_FILE) as handle:
                        owner = int(handle.read().strip())
                        recorded = os.fstat(handle.fileno())
                    if _process_exists(owner) is not False:
                        return None
                    current = os.stat(_STARTUP_LOCK_FILE)
                    if (current.st_ino, current.st_mtime_ns) != (
                        recorded.st_ino, recorded.st_mtime_ns,
                    ):
                        return None
                except (OSError, ValueError):
                    return None
                _debug_log(f"Stale startup lock detected (age={lock_age:.0f}s > {_STARTUP_LOCK_MAX_AGE}s), removing")
                try:
                    os.unlink(_STARTUP_LOCK_FILE)
                except OSError:
                    pass
                # Retry acquisition after removing stale lock
                try:
                    fd = os.open(_STARTUP_LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    os.write(fd, str(os.getpid()).encode())
                    return fd
                except (FileExistsError, OSError):
                    pass
        except OSError:
            pass
        return None


def _release_startup_lock(fd: int) -> None:
    """Release the startup lock by closing and removing the lock file."""
    try:
        os.close(fd)
    except OSError:
        pass
    try:
        os.unlink(_STARTUP_LOCK_FILE)
    except OSError:
        pass


class ApiStartup(NamedTuple):
    """What a session's autostart concluded, for the MCP entry points.

    *reason* is the one its journal event carries (healthy_saved_port, started,
    api_not_answering ...). *held_message* is set when the API's address cannot be
    used now: what holds it does not answer, or is another program. The entry point
    then holds the session's requests until the address answers, and they answer
    this text (design 4.9) instead of waiting out their timeouts or reaching that
    program.
    """

    reason: str
    held_message: str = ""

    @property
    def held(self) -> bool:
        return bool(self.held_message)


def _skipped(reason: str, **fields) -> ApiStartup:
    """Record that the autostart leaves the API as it is; requests go as before."""
    _record_event("api.autostart.skipped", reason=reason, **fields)
    return ApiStartup(reason)


def _reused(port: int, reason: str, **fields) -> ApiStartup:
    _record_event("api.autostart.reused", port=port, reason=reason, **fields)
    return ApiStartup(reason)


def _ensure_api_running() -> ApiStartup:
    """Auto-start the FastAPI subprocess if it is not already running; return what it
    concluded (ApiStartup).

    Uses a PID file (aiteam-api.pid in the system temp directory) and an atomic
    startup lock file to prevent duplicate uvicorn launches when multiple MCP
    sessions start concurrently. The lock is held only during the startup sequence
    and released immediately afterwards.

    The MCP host waits for the session's handshake meanwhile, so every wait for an
    address that does not answer, the wait for another session's startup included,
    falls within one budget: _UNANSWERED_API_WAIT_SECONDS from the first probe.

    Port discovery logic:
    0. If AITEAM_API_URL env var is set, trust it completely (manual override).
    1. Fast path: check port file's saved port; if /api/health responds with
       correct version, return immediately (reuse existing session).
    2. Check default port 8000: if healthy, adopt it and update port file.
    3. Acquire atomic startup lock before starting a new process. While another
       session holds it, reuse its API once it answers, or take the lock once
       that session is done; past the budget, hold the session's requests.
    4. PID file names a live API: wait for it to answer; when it stays silent,
       report it and leave it running (never stop and replace it).
    5. Choose the port (_choose_start_port): an API process holding the default or the
       registered port without answering is waited for and reported, never
       duplicated; one answering with this version is reused; a holder that may
       be the API is left alone; a new port only when another program holds the
       default one and none was ever registered.
    6. Start a fresh uvicorn subprocess on the chosen port, write port file.
    """
    import aiteam as _aiteam_pkg

    current_version = _aiteam_pkg.__version__
    _debug_log(f"=== _ensure_api_running start (version={current_version}) ===")
    _record_event("api.autostart.begin")

    # 0. If user manually set AITEAM_API_URL, do not interfere with port selection
    if os.environ.get("AITEAM_API_URL"):
        _debug_log("AITEAM_API_URL set by environment, skipping auto port discovery")
        return _skipped("manual_api_url")

    # No data directory: the API would refuse to start, and starting it on a new
    # empty database would hide where the data went. The session's start hook
    # reports data_dir_missing (docs/config-dir-compat-design.md §5.3).
    try:
        os_data_dir()
    except DataDirMissing as exc:
        logger.warning("Not starting the API: %s", exc)
        return _skipped("data_dir_missing")
    # A data directory migration stopped the API on purpose and restarts it itself
    # at the end; starting one here would open the database under the mover.
    lock = migration_lock()
    if lock is not None:
        logger.warning("Not starting the API: a data directory migration is running (%s)", lock["path"])
        return _skipped("data_dir_migrating")

    # The one budget of every wait below (see the docstring).
    deadline = time.monotonic() + _UNANSWERED_API_WAIT_SECONDS
    # 1. Fast path: check saved port file — another session may already have started
    saved_port = _get_api_port()
    if _is_api_healthy_on_port(saved_port, timeout=2):
        running_version = _get_running_api_version_on_port(saved_port, timeout=2)
        if running_version == current_version:
            logger.info(
                "FastAPI already running on port %d (version=%s), skipping auto-start",
                saved_port,
                running_version,
            )
            _reconcile_api_pid(saved_port)
            return _reused(saved_port, "healthy_saved_port")
        if psutil is None:
            logger.warning("Cannot verify old API ownership without psutil; leaving runtime unchanged")
            return _skipped("ownership_unverified", port=saved_port)
        # Version mismatch — kill stale process and restart
        _record_event("api.autostart.restart_requested", port=saved_port, reason="version_mismatch")
        logger.info(
            "Stale API detected on port %d (running=%s, current=%s) — restarting",
            saved_port,
            running_version,
            current_version,
        )
        _kill_port_occupant(saved_port, keep_version=current_version)
        time.sleep(1)

    # 2. Check default port 8000 (covers first-run without a port file)
    if saved_port != _DEFAULT_PORT and _is_api_healthy_on_port(_DEFAULT_PORT, timeout=2):
        running_version = _get_running_api_version_on_port(_DEFAULT_PORT, timeout=2)
        if running_version == current_version:
            logger.info(
                "FastAPI found on default port %d (version=%s), adopting",
                _DEFAULT_PORT,
                running_version,
            )
            _save_api_port(_DEFAULT_PORT)
            _reconcile_api_pid(_DEFAULT_PORT)
            return _reused(_DEFAULT_PORT, "healthy_default_port")

    # 3. Acquire startup lock — prevent multiple MCP sessions from racing to start the API
    startup_lock_fd = _acquire_startup_lock()
    if startup_lock_fd is None:
        waited = _await_other_startup(current_version, deadline)
        if isinstance(waited, ApiStartup):
            return waited
        startup_lock_fd = waited
    try:
        return _ensure_api_running_locked(current_version, deadline)
    finally:
        _release_startup_lock(startup_lock_fd)


def _await_other_startup(current_version: str, deadline: float) -> int | ApiStartup:
    """Another session holds the startup lock: reuse its API once it answers with this
    version, or take the lock once that session is done and decide here, before
    *deadline*. Returns the lock, or the outcome."""
    _record_event("api.autostart.waiting", reason="startup_lock_busy")
    _debug_log("Startup lock held by another session, waiting for the API to answer")
    logger.info("Another MCP session is starting the API - waiting")
    # Counted as well as timed: the wait ends under a frozen or mocked clock too.
    for _ in range(_answer_polls()):
        port = _get_api_port()
        remaining = deadline - time.monotonic()
        if remaining > 0 and _get_running_api_version_on_port(port, timeout=min(2.0, remaining)) == current_version:
            logger.info("API answered on port %d while waiting for the startup lock", port)
            _reconcile_api_pid(port)
            return _reused(port, "healthy_after_lock_wait")
        # Only the lock acquisition helper may establish that an owner is gone.
        lock_fd = _acquire_startup_lock()
        if lock_fd is not None:
            return lock_fd
        if deadline - time.monotonic() <= 0:
            break
        time.sleep(min(_ANSWER_POLL_SECONDS, max(0.0, deadline - time.monotonic())))
    return _leave_api_alone(
        "startup_lock_timeout",
        f"本机服务 {_UNANSWERED_API_WAIT_SECONDS:g} 秒内没有应答，另一个会话正在启动或等待它。"
        "没有另起服务，也没有终止它。稍后重试即可。",
    )


def _api_port_claim(pid: int) -> str | None:
    """Why *pid* may still serve an API port: it listens on one, or the
    listeners there cannot all be seen. None when neither holds."""
    try:
        if any(pid in _listener_pids(port) for port in {_get_api_port(), _DEFAULT_PORT}):
            return "recorded_pid_on_api_port"
    except UnverifiedListenersError:
        return "listeners_unverified"
    return None


# How long a session's autostart waits, in all, for an address that does not answer
# (a busy machine, a slow startup, another session's startup) before it reports it.
# It never stops that API, nor starts another, for not answering
# (docs/shared-local-service-design.md 4.4, 4.11). The MCP host waits for the handshake
# meanwhile: about 30 seconds in Claude Code, with the imports and a probe past the
# budget still to come.
_UNANSWERED_API_WAIT_SECONDS = 15
_ANSWER_POLL_SECONDS = 0.5
_FREE, _ANSWERING = "free", "answering"


def _answer_polls() -> int:
    """A count that ends a wait under a frozen or mocked clock too."""
    return int(_UNANSWERED_API_WAIT_SECONDS / _ANSWER_POLL_SECONDS) + 1


class _PortState(NamedTuple):
    """What holds a port: _FREE, _ANSWERING, or a holder that does not answer judged
    _OURS, _NOT_OURS or _UNKNOWN."""

    state: str
    version: str | None = None  # what an answering API reports
    pid: int | None = None  # the API process holding a silent port


def _connection_refused(port: int) -> bool:
    """Only a refused connection shows that nothing listens. A stopped API whose
    accept queue is full lets a connection time out instead."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(1)
        return probe.connect_ex((API_HOST, port)) == errno.ECONNREFUSED


def _port_state(port: int) -> _PortState:
    if _connection_refused(port):
        return _PortState(_FREE)
    version = _get_running_api_version_on_port(port, timeout=2)
    return _PortState(_ANSWERING, version=version) if version is not None else _port_holder(port)


def _port_holder(port: int) -> _PortState:
    """The listeners of a port that does not answer, judged by the identity check
    every signal is guarded with (M55).

    Waiting on a process never signals it, so one API process among the listeners
    is enough to wait (the launcher that handed it the socket may hold it as well).
    Another program needs every listener confirmed unrelated.
    """
    try:
        listeners = _listener_pids(port)
    except UnverifiedListenersError:
        return _PortState(_UNKNOWN)
    if not listeners:
        return _PortState(_FREE)
    verdicts = {pid: _classify_api_process(pid)[0] for pid in listeners}
    ours = sorted(pid for pid, verdict in verdicts.items() if verdict == _OURS)
    if ours:
        return _PortState(_OURS, pid=ours[0])
    if set(verdicts.values()) == {_NOT_OURS}:
        return _PortState(_NOT_OURS)
    return _PortState(_UNKNOWN)


def _await_api_answer(port: int, deadline: float | None = None) -> str | None:
    """The version the API on *port* answers with before *deadline* (the session's
    budget; a whole wait from now when none is given), or None."""
    if deadline is None:
        deadline = time.monotonic() + _UNANSWERED_API_WAIT_SECONDS
    for _ in range(_answer_polls()):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        version = _get_running_api_version_on_port(port, timeout=min(2.0, remaining))
        if version is not None:
            return version
        time.sleep(min(_ANSWER_POLL_SECONDS, max(0.0, deadline - time.monotonic())))
    return None


def _leave_api_alone(reason: str, message: str, **fields) -> ApiStartup:
    """Record, log and show the user why the API is left as it is and nothing starts.
    Its address cannot be used now: the session holds its requests, which answer
    *message* until the address answers."""
    logger.warning(message)
    _debug_log(message)
    return _skipped(reason, **fields)._replace(held_message=message)


def _report_unanswered_api(pid: int, port: int) -> ApiStartup:
    stop = f"taskkill /PID {pid} /F" if sys.platform == "win32" else f"kill {pid}"
    return _leave_api_alone(
        "api_not_answering",
        f"本机服务（进程 {pid}）在运行，但 {_UNANSWERED_API_WAIT_SECONDS:g} 秒内没有应答，可能是机器负载高。"
        f"没有另起服务，也没有终止它。稍后重试；一直不应答时先结束这个进程（{stop}），"
        "再重开会话，会自动拉起新的服务。",
        target_pid=pid, port=port,
    )


def _adopt_api(port: int, reason: str) -> ApiStartup:
    _save_api_port(port)
    _reconcile_api_pid(port, lock_held=True)
    return _reused(port, reason)


def _replace_answering_api(port: int, current_version: str) -> int | ApiStartup:
    """An API of another version answers on *port*: replace it and start there, or
    the outcome when it stays (a concurrent session replaced it, or it cannot be
    stopped)."""
    _record_event("api.autostart.restart_requested", port=port, reason="version_mismatch")
    logger.warning("Port %d occupied by our API (wrong version); replacing it", port)
    outcome = _kill_port_occupant(port, keep_version=current_version)
    if outcome == "replaced_concurrently":
        return _adopt_api(port, "replaced_concurrently")
    if outcome not in ("terminated", None):
        # It still holds the port: a start there would fail to bind only after
        # initializing the database. _kill_port_occupant recorded why it stayed.
        return ApiStartup(outcome)
    time.sleep(1)
    return port


def _choose_start_port(current_version: str, deadline: float | None = None) -> int | ApiStartup:
    """Step 5: the port to start the API on, or the outcome when none is started.

    The service may already hold the default port or the registered one without
    answering in time. A port held by an API process is waited for (until
    *deadline*) and never replaced for its silence; one whose holder may be the API
    is left alone; one answering with this version is reused as it is. An answering
    API of another version is replaced in place. Only when another program holds
    every address is a new port chosen, and only for a database that never
    registered one (design 4.4).
    """
    registered = _registered_api_port()
    candidates = dict.fromkeys(candidate for candidate in (_DEFAULT_PORT, registered) if candidate)
    states: dict[int, _PortState] = {}
    for port in candidates:
        state, reason = _port_state(port), "healthy_on_recheck"
        if state.state == _OURS:
            _record_event("api.autostart.waiting", target_pid=state.pid, port=port,
                          reason="port_holder_not_answering")
            version = _await_api_answer(port, deadline)
            if version is None:
                return _report_unanswered_api(state.pid, port)
            state, reason = _PortState(_ANSWERING, version=version), "healthy_after_wait"
        elif state.state == _UNKNOWN:
            return _leave_api_alone(
                "port_holder_unverified",
                f"端口 {port} 被占用且没有应答，无法核实占用它的是不是本机服务。没有另起服务，也没有终止它。",
                port=port,
            )
        if state.state == _ANSWERING and state.version == current_version:
            return _adopt_api(port, reason)
        states[port] = state
    for port, state in states.items():
        if state.state == _ANSWERING:
            return _replace_answering_api(port, current_version)
    for port, state in states.items():
        if state.state == _FREE:
            return port
    if registered is not None:
        return _leave_api_alone(
            "port_held_by_other_program",
            f"原服务端口 {registered} 已被其他程序占用，已有连接地址未更改，没有另起服务。"
            "结束占用该端口的程序后重开会话即可。",
            port=registered,
        )
    port = _find_free_port()
    logger.info("Port %d is held by another program and none was registered; starting on port %d",
                _DEFAULT_PORT, port)
    _debug_log(f"Port {_DEFAULT_PORT} held by another program, none registered: using port {port}")
    return port


def _ensure_api_running_locked(current_version: str, deadline: float | None = None) -> ApiStartup:
    """Inner implementation of _ensure_api_running, called while holding the startup
    lock; waits end at *deadline*, the session's budget."""
    # Without process inspection, an occupied managed/default port cannot be
    # classified as unrelated. Do not create a second API on another port.
    if psutil is None and any(
        _is_port_open(port=port) for port in {_get_api_port(), _DEFAULT_PORT}
    ):
        logger.warning("Port ownership cannot be verified without psutil; skipping auto-start")
        return _skipped("ownership_unverified")

    # 4. PID file present: another MCP session may have already started the API
    existing_pid = _read_pid_file()
    if existing_pid is None:
        try:
            with open(_PID_FILE) as handle:
                recorded_pid = int(handle.read().strip())
            if recorded_pid > 0 and _process_exists(recorded_pid) is not False:
                if _classify_api_process(recorded_pid)[0] != _NOT_OURS:
                    logger.warning("Recorded API process cannot be verified; leaving runtime unchanged")
                    return _skipped("recorded_pid_unverified", target_pid=recorded_pid)
                # A command that names nothing of the OS may still be a launcher
                # of the API: one serving an API port may be ours.
                claim = _api_port_claim(recorded_pid)
                if claim:
                    logger.warning("Recorded PID may serve an API port (%s); leaving runtime unchanged", claim)
                    return _skipped(claim, target_pid=recorded_pid)
                # The recorded API is gone and its PID was reused: drop the
                # record (we hold the startup lock) and start normally. A record
                # we cannot remove could not be replaced after the spawn either.
                try:
                    os.unlink(_PID_FILE)
                except FileNotFoundError:
                    pass
                except OSError:
                    logger.warning("Stale API PID record cannot be removed; leaving runtime unchanged")
                    return _skipped("stale_pid_not_removable", target_pid=recorded_pid)
                _record_event("api.autostart.stale_pid_cleared", target_pid=recorded_pid, reason="recorded_pid_not_api")
                logger.info("Recorded API PID=%d now belongs to another process; cleared it", recorded_pid)
        except (OSError, ValueError):
            pass
    if existing_pid is not None:
        saved_port = _get_api_port()
        _record_event("api.autostart.waiting", target_pid=existing_pid, port=saved_port, reason="existing_pid")
        logger.info("PID file found (pid=%d); waiting up to %ss for the API on port %d",
                    existing_pid, _UNANSWERED_API_WAIT_SECONDS, saved_port)
        if _await_api_answer(saved_port, deadline) is None:
            # Silent is not gone: the recorded API is reported, never stopped and
            # replaced (design 4.11, reduction 2). Recovery is an explicit restart.
            return _report_unanswered_api(existing_pid, saved_port)
        logger.info("API became healthy while waiting (pid=%d, port=%d)", existing_pid, saved_port)
        _reconcile_api_pid(saved_port, lock_held=True)
        return _reused(saved_port, "healthy_existing_pid", target_pid=existing_pid)

    # 5. Choose the port to start on, or leave a silent or unidentified holder alone
    port = _choose_start_port(current_version, deadline)
    if isinstance(port, ApiStartup):
        return port
    return _start_api(port, current_version)


def _start_api(port: int, current_version: str) -> ApiStartup:
    """Steps 6 and 7: start the API on *port* (the startup lock is held), record it,
    and wait for its health answer."""
    global _api_process

    # 6. Start fresh API subprocess on the chosen port
    _debug_log(f"Starting fresh API subprocess on port {port} (version={current_version})")
    logger.info("Starting FastAPI subprocess on port %d (version=%s)...", port, current_version)
    _record_event("api.autostart.spawn_attempt", port=port)
    try:
        # stderr → append-mode file (parent's handle closed right after Popen; the
        # child keeps its own dup'd fd). Keeps startup errors inspectable without
        # the never-drained-PIPE freeze. stdout stays DEVNULL (protects MCP stdio).
        with open(_api_stderr_log(), "ab") as _stderr_fh:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "aiteam.api.app:create_app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--factory",
                ],
                # Do not keep the MCP host's input pipe open in the shared API.
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=_stderr_fh,
                # The shared API must not carry this session's inbox token or identity.
                env=scrub_session_env(),
                # The shared API must outlive signals to the launching MCP group.
                start_new_session=os.name == "posix",
            )
    except Exception as exc:
        _record_event(
            "api.autostart.failed", port=port, reason="spawn_error", exception_type=type(exc).__name__,
        )
        _debug_log(f"Failed to start API: {exc}")
        logger.warning("Failed to start FastAPI subprocess: %s", exc)
        return ApiStartup("spawn_error")

    _api_process = proc
    _record_event("api.autostart.spawned", target_pid=proc.pid, port=port)
    try:
        _write_pid_file(proc.pid, lock_held=True)
        _save_api_port(port)
    except Exception as exc:
        _record_event(
            "api.autostart.failed", target_pid=proc.pid, port=port,
            reason="runtime_state_write_error", exception_type=type(exc).__name__,
        )
        raise
    atexit.register(_cleanup_api)
    _debug_log(f"API process started PID={proc.pid} port={port}, waiting for health...")

    # 7. Wait for health endpoint to respond
    for _i in range(20):
        time.sleep(0.5)
        if _is_api_healthy_on_port(port, timeout=2):
            _record_event("api.autostart.ready", target_pid=proc.pid, port=port)
            _debug_log(f"API healthy (PID={proc.pid}, port={port})")
            logger.info("FastAPI subprocess is ready (pid=%d, port=%d)", proc.pid, port)
            return ApiStartup("started")
        if proc.poll() is not None:
            _record_event(
                "api.autostart.failed", target_pid=proc.pid, port=port,
                reason="child_exited", returncode=proc.returncode,
            )
            # stderr now goes to _api_stderr_log() (not a PIPE): tail the file
            # to preserve the premature-exit post-mortem snapshot.
            stderr_out = ""
            try:
                with open(_api_stderr_log(), "rb") as _f:
                    _f.seek(0, os.SEEK_END)
                    _size = _f.tell()
                    _f.seek(max(0, _size - 2000))
                    stderr_out = _f.read().decode("utf-8", errors="replace")
            except OSError:
                pass
            _debug_log(f"API exited prematurely code={proc.returncode} stderr={stderr_out}")
            logger.warning(
                "FastAPI subprocess exited prematurely (code=%s)", proc.returncode
            )
            _api_process = None
            try:
                os.unlink(_PID_FILE)
            except OSError:
                pass
            return ApiStartup("child_exited")
    _debug_log(f"API did not become healthy within 10s on port {port}")
    _record_event("api.autostart.failed", target_pid=proc.pid, port=port, reason="health_timeout")
    logger.warning("FastAPI subprocess did not become healthy within 10s on port %d", port)
    return ApiStartup("health_timeout")
