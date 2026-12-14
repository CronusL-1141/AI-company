"""Identify local API processes and publish the compatibility PID record."""

from __future__ import annotations

import os
import shlex
import subprocess
import tempfile
import time
from pathlib import Path

from aiteam.atomic_write import write_text_atomically
from aiteam.runtime.listeners import UnverifiedListenersError as UnverifiedListenersError
from aiteam.runtime.listeners import listener_pids as listener_pids

try:
    import psutil
except ImportError:
    psutil = None

_PID_FILE = os.path.join(tempfile.gettempdir(), "aiteam-api.pid")


def pid_record_path() -> Path:
    """Path of the legacy PID record shared with older installs."""
    return Path(_PID_FILE)


def read_pid_record() -> tuple[int, float]:
    """Read the positive PID and the opened record's modification time."""
    with pid_record_path().open(encoding="utf-8") as handle:
        pid = int(handle.read().strip())
        recorded_at = os.fstat(handle.fileno()).st_mtime
    if pid <= 0:
        raise ValueError("PID must be positive")
    return pid, recorded_at


def write_api_pid(pid: int) -> None:
    """Atomically refresh the temporary compatibility record."""
    if pid <= 0:
        raise ValueError("PID must be positive")
    write_text_atomically(pid_record_path(), str(pid), fsync=True)


def process_exists(pid: int) -> bool | None:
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


API_APP = "aiteam.api.app:create_app"


def _program_name(arg: str) -> str:
    name = os.path.basename(arg).lower()
    return name.removesuffix(".exe").removesuffix("-script.py")


def is_api_executable(path: str) -> bool:
    """Whether the actual executable can run one of the API entry points."""
    program = _program_name(path)
    return program.startswith("python") or program in ("uvicorn", "aiteam")


def is_api_command(args: list[str]) -> bool:
    """Match the API entry points, not arbitrary command-line substrings.

    Accepted: uvicorn run as ``python -m uvicorn``, as its console script
    (``uvicorn`` or ``python .../uvicorn``) with the app as any later argument,
    so --reload/--workers may sit on either side; and ``aiteam up`` (console
    script or ``python -m aiteam.cli.app``), and the runtime serve module.
    Reload and worker children run multiprocessing's spawn_main and are not
    matched here; api_listener_owner accounts for them.
    """
    if args[1:] == ["-I", "-B", "-X", "utf8", "-m", "aiteam.desktop.host", "resident"]:
        return True
    if args[1:3] == ["-m", "uvicorn"]:
        return API_APP in args[3:]
    if args[1:3] == ["-m", "aiteam.runtime.serve"]:
        return True
    if args[1:4] in (["-m", "aiteam", "up"], ["-m", "aiteam.cli.app", "up"]):
        return True
    for index in (0, 1):
        if index >= len(args):
            break
        program = _program_name(args[index])
        if program == "uvicorn":
            return API_APP in args[index + 1:]
        if program == "aiteam":
            return args[index + 1:index + 2] == ["up"]
    return False


# NOT_OURS requires evidence of absence or a foreign process. Unreadable
# metadata and an unrecognized command that may still serve the API are unknown.
OURS, NOT_OURS, UNKNOWN = "ours", "not_ours", "unknown"


def _may_run_api(command: str) -> bool:
    return "aiteam" in command.lower() or "--multiprocessing-fork" in command


def _classify_api_process_from_ps(pid: int) -> tuple[str, float | None]:
    """Read owner, state, birth time and command without optional dependencies."""
    if os.name != "posix":
        return UNKNOWN, None
    exists = process_exists(pid)
    if exists is not True:
        return (NOT_OURS if exists is False else UNKNOWN), None
    try:
        result = subprocess.run(
            ["/bin/ps", "-ww", "-p", str(pid), "-o", "uid=,stat=,lstart=,command="],
            capture_output=True, text=True, timeout=3, check=True,
            env={**os.environ, "LC_ALL": "C"},
        )
        fields = result.stdout.strip().split(None, 7)
        if len(fields) != 8:
            return UNKNOWN, None
        if int(fields[0]) != os.getuid() or fields[1].startswith(("Z", "X")):
            return NOT_OURS, None
        command = fields[7]
        try:
            matched = is_api_command(shlex.split(command))
        except ValueError:
            matched = False
        if not matched:
            # Only reached without psutil. ps joins argv with spaces, so an
            # interpreter path containing a space can hide a real API.
            return (UNKNOWN if _may_run_api(command) else NOT_OURS), None
        return OURS, time.mktime(time.strptime(" ".join(fields[2:7]), "%a %b %d %H:%M:%S %Y"))
    except (OSError, ValueError, subprocess.SubprocessError):
        return UNKNOWN, None


def classify_api_process(pid: int, *, held_database: Path | None = None) -> tuple[str, float | None]:
    """Return (verdict, creation time). Only OURS carries a creation time."""
    if pid <= 0:
        return UNKNOWN, None
    if psutil is None:
        return _classify_api_process_from_ps(pid)
    try:
        process = psutil.Process(pid)
        if process.status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
            return NOT_OURS, None
        if hasattr(os, "getuid") and process.uids().real != os.getuid():
            return NOT_OURS, None
        args = process.cmdline()
        if not args or not process.is_running():
            return UNKNOWN, None
        if not is_api_command(args):
            # With an independently verified open handle, the exact database
            # filename is data, not evidence of an API wrapper. Keep argv[0],
            # every other argument and the less precise ps fallback intact.
            if held_database is not None:
                args = [args[0], *(arg for arg in args[1:] if arg != str(held_database))]
            return (UNKNOWN if _may_run_api(" ".join(args)) else NOT_OURS), None
        if not is_api_executable(process.exe()):
            return UNKNOWN, None
        return OURS, process.create_time()
    except psutil.NoSuchProcess:
        return NOT_OURS, None
    except (psutil.Error, OSError, ValueError):
        return UNKNOWN, None


def api_process_identity(pid: int) -> float | None:
    """Return creation time only for a live API process owned by this user."""
    verdict, created = classify_api_process(pid)
    return created if verdict == OURS else None


def is_api_worker(process: psutil.Process, parent_pid: int) -> bool:
    """Check a direct multiprocessing worker of an already verified API parent.

    The same command with no verified parent leaves ownership unknown.
    Inspection errors are propagated for the caller to treat as unverified.
    """
    if process.ppid() != parent_pid or not process.is_running():
        return False
    if hasattr(os, "getuid") and process.uids().real != os.getuid():
        return False
    args = process.cmdline()
    return (
        len(args) >= 4 and args[-3] == "-c" and args[-1] == "--multiprocessing-fork"
        and args[-2].startswith("from multiprocessing.spawn import spawn_main; spawn_main(")
        and is_api_executable(process.exe())
    )


def api_listener_owner(listeners: set[int]) -> int | None:
    """Return the process that owns the API listeners, or None when ambiguous.

    A single listener is returned as is; callers still verify its identity.
    With --reload or --workers the main process and its spawned children all
    hold the listening socket: accept that only when exactly one listener is
    an API process and every other listener is one of its direct workers.
    """
    if len(listeners) == 1:
        return next(iter(listeners))
    if not listeners or psutil is None:
        return None
    mains = [pid for pid in listeners if api_process_identity(pid) is not None]
    if len(mains) != 1:
        return None
    try:
        if any(not is_api_worker(psutil.Process(pid), mains[0]) for pid in listeners - {mains[0]}):
            return None
    except (psutil.Error, OSError):
        return None
    return mains[0]
