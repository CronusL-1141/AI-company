"""Discover live local Codex terminals and native thread writers."""

from __future__ import annotations

import os
import re
import sys
from collections import defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from threading import Lock
from time import monotonic
from types import MappingProxyType
from typing import Literal
from uuid import UUID

import psutil

from aiteam.api import _codex_state
from aiteam.api.codex_window_locks import (
    WRITER_LOCK_DIR,
    WriterLock,
    has_terminal_stdio,
    writer_lock_still_held,
    writer_locks,
)
from aiteam.paths import CODEX_DEFAULT_HOME
from aiteam.services import managed_paths

_WindowKind = Literal["standalone", "daemon"]
_CODEX_NATIVE_NAME = re.compile(r"codex(?:-(?:aarch64|x86_64)-(?:apple-darwin|(?:unknown-)?linux-(?:gnu|musl)))?")
_VALUE_OPTIONS = {
    "-c", "--config", "--enable", "--disable", "-C", "--cd", "-m", "--model", "-p", "--profile",
    "-a", "--ask-for-approval", "-s", "--sandbox", "--remote", "--remote-token-env",
    "-i", "--image", "--add-dir", "--local-provider", "--profile-v2", "--permission-profile",
    "--oss-provider", "--cloud-environment", "--listen",
}
# Codex's CLI forwards an unrecognized positional prompt to the TUI.
_NON_TUI_COMMANDS = {
    "app", "archive", "completion", "debug", "delete", "doctor", "e", "exec", "exec-server", "execpolicy",
    "features", "git-credential", "help", "login", "logout", "mcp", "migrate-nfs-db", "migrate-rollouts",
    "plugin", "queue", "remote-control", "responses-api-proxy", "review", "sandbox", "tcp-tunnel",
    "unarchive", "update",
}
_EXIT_OPTIONS = {"-h", "--help", "-V", "--version", "--codex-run-as-sandbox-launcher"}
_QUEUE_DB_NAME = "queue_1.sqlite"
_CACHE_SECONDS = 1.0
_scan_lock = Lock()
_cached: tuple[float, WindowSnapshot] | None = None


@dataclass(frozen=True)
class WindowTarget:
    thread_id: str
    pid: int
    process_start_token: float
    kind: _WindowKind
    cwd: Path | None
    codex_home: Path | None
    sqlite_home: Path | None
    routing_known: bool = True
    window_unambiguous: bool = True
    launch_id: str | None = field(default=None, repr=False)
    executable: Path | None = field(default=None, repr=False)

    def home_for(self, reported: Path | None) -> Path | None:
        """Prefer the verified lock owner's home over a hook report."""
        return self.codex_home or reported


@dataclass(frozen=True)
class OrcaPane:
    """Private local delivery coordinates observed on the standalone writer."""

    handle: str
    pane_key: str
    worktree: str

    @classmethod
    def from_environment(cls, environment: Mapping[str, str]) -> OrcaPane | None:
        handle = environment.get("ORCA_TERMINAL_HANDLE", "")
        pane_key = environment.get("ORCA_PANE_KEY", "")
        worktree = environment.get("ORCA_WORKTREE_ID", "")
        tab, _, leaf = pane_key.partition(":")
        if (not handle.startswith("term_") or not _launch_id(handle[5:]) or not _launch_id(tab)
                or not _launch_id(leaf) or not worktree or not worktree.isprintable()):
            return None
        return cls(handle, pane_key, worktree)


@dataclass(frozen=True)
class CodexWindow:
    window_id: str
    pid: int
    process_start_token: float
    thread_id: str | None
    cwd: Path | None
    codex_home: Path | None
    launch_source: Literal["terminal", "orca", "vscode", "unknown"]
    mode: Literal["standalone", "daemon", "app-server", "unknown"]
    cwd_kind: Literal["thread", "launch", "identity", "workspace", "unknown"]
    reason: str = ""
    launch_id: str | None = None
    active: bool | None = None
    tab_thread_id: str | None = None
    remote_socket: Path | None = field(default=None, repr=False)
    shared_socket: Path | None = field(default=None, repr=False)
    shared_socket_files: tuple[tuple[int, int], ...] = field(default=(), repr=False)
    unregistered_thread_cwd: Path | None = field(default=None, repr=False)
    orca_pane: OrcaPane | None = field(default=None, repr=False)


@dataclass(frozen=True)
class WindowSnapshot:
    """Native terminals and thread writers, each observed at the same scan."""

    targets: Mapping[str, tuple[WindowTarget, ...]]
    complete: bool
    diagnostics: tuple[str, ...] = ()
    windows: tuple[CodexWindow, ...] = ()


def terminal_window_id(pid: int, started: float) -> str:
    """The same terminal generation is observable from its writer and its live hooks."""
    return f"{pid}:{started}"


def codex_process_start(process: psutil.Process) -> float:
    """The kernel's fixed process start value, as used by psutil for PID reuse."""
    if (psutil.OSX or psutil.LINUX) and psutil.version_info >= (7, 1):
        # Darwin returns the original p_start, skipping the boot wall-clock correction.
        # Linux returns seconds since boot, without adding the boot wall time.
        return process._proc.create_time(monotonic=True)
    if psutil.LINUX:
        from psutil import _pslinux

        # Older psutil versions expose the same /proc start ticks only through the parser.
        return float(process._proc._parse_stat_file()["create_time"]) / _pslinux.CLOCK_TICKS
    # Darwin before 7.1 already reports the original p_start from its kernel snapshot.
    return process.create_time()


def _codex_processes() -> Iterator[psutil.Process]:
    for process in psutil.process_iter(attrs=["name"]):
        name = process.info["name"] or ""
        if name == "codex" or name.startswith("codex-"):
            yield process


def native_executable(path: str) -> bool:
    return _CODEX_NATIVE_NAME.fullmatch(Path(path).name) is not None


class ProcessChangedError(ValueError):
    """A different process owns the PID or it no longer qualifies for this role."""


@dataclass(frozen=True)
class VerifiedProcess:
    process: psutil.Process = field(compare=False)
    started: float
    executable: str | None


def verified_process(pid: int, started: float | None = None, *, native: bool = False,
                     live: bool = False) -> VerifiedProcess:
    """Read a fresh identity, distinguishing a mismatch from denied inspection.

    Only the native client and writer require a Codex executable. A bridge
    or a host without open files also has to pass the zombie check.
    """
    process = psutil.Process(pid)
    owners = process.uids()
    if owners.real != os.getuid() or owners.effective != os.geteuid():
        raise ProcessChangedError("process owner changed")
    if live and process.status() == psutil.STATUS_ZOMBIE:
        raise ProcessChangedError("process exited")
    executable = None
    if native:
        executable = process.exe()
        if not native_executable(executable):
            raise ProcessChangedError("Codex executable changed")
    actual = codex_process_start(process)
    if started is not None and actual != started:
        raise ProcessChangedError("PID reused")
    return VerifiedProcess(process, actual, executable)


def _directory(value: str | os.PathLike) -> Path | None:
    if not value or "\0" in os.fspath(value):
        return None
    path = Path(value)
    if not path.is_absolute():
        return None
    resolved = path.resolve()
    if resolved.is_dir() and os.access(resolved, os.R_OK | os.X_OK):
        return resolved
    return None


@dataclass(frozen=True)
class _ProcessPaths:
    home: Path | None = None
    sqlite_home: Path | None = None
    routing_known: bool = False
    explicit_home: bool = False
    launch_id: str | None = None
    orca_pane: OrcaPane | None = field(default=None, repr=False)


def _default_home_with_open_queue(process: psutil.Process) -> Path | None:
    import pwd

    # The API's environment can refer to another account. Confirm the system
    # default using a queue file already open by this exact lock holder.
    try:
        user_folder = pwd.getpwuid(os.getuid()).pw_dir
        home = _directory(CODEX_DEFAULT_HOME.replace("~", user_folder, 1))
        if home is None:
            return None
        queue_paths = {
            Path(file.path).resolve() for file in process.open_files()
            if Path(file.path).name == _QUEUE_DB_NAME
        }
    except (psutil.AccessDenied, OSError, RuntimeError, KeyError):
        return None
    return home if queue_paths == {home / _QUEUE_DB_NAME} else None


def _launch_id(value: str) -> str | None:
    try:
        canonical = str(UUID(value))
    except ValueError:
        return None
    return canonical if canonical == value else None


def _paths_from_process(process: psutil.Process, cwd: Path | None) -> _ProcessPaths:
    # The platform returns the whole environment block. Copy only the allowlisted fields.
    environment = process.environ()
    codex_home = environment.get("CODEX_HOME")
    sqlite_home = environment.get("CODEX_SQLITE_HOME", "").strip()
    launch_id = _launch_id(environment.get("AITEAM_LAUNCH_ID", ""))
    pane = OrcaPane.from_environment(environment)
    del environment

    # CODEX_HOME is based on the process directory. SQLite paths are relative to
    # the selected workspace, which can differ when Codex was launched with -C.
    if codex_home and not Path(codex_home).is_absolute():
        codex_home = str(Path(process.cwd()) / codex_home)
    home = _directory(codex_home) if codex_home else _default_home_with_open_queue(process)
    sqlite = None
    if sqlite_home:
        sqlite_path = Path(sqlite_home)
        if sqlite_path.is_absolute():
            sqlite = _directory(sqlite_path)
        elif cwd is not None and sqlite_home.split("/", 1)[0] != "~":
            sqlite = _directory(cwd / sqlite_path)
    return _ProcessPaths(
        home=home, sqlite_home=sqlite, routing_known=not sqlite_home or sqlite is not None,
        explicit_home=bool(codex_home), launch_id=launch_id, orca_pane=pane,
    )


def _home_matches_lock(home: Path, lock: WriterLock) -> bool:
    try:
        directory = home / WRITER_LOCK_DIR
        target = directory / lock.path.name
        managed_paths.check(directory, target)
        return directory.samefile(lock.path.parent) and lock.same_file(target.stat())
    except FileNotFoundError:
        return False


def _first_positional(args: list[str]) -> str | None:
    remaining = iter(args)
    for arg in remaining:
        if arg in _VALUE_OPTIONS:
            next(remaining, None)
        elif not arg.startswith("-"):
            return arg
    return None


def _queue_uses_launch_override(args: list[str]) -> bool:
    remaining = iter(args)
    for arg in remaining:
        if arg in {"--profile", "--profile-v2"} or arg.startswith(("-p", "--profile=", "--profile-v2=")):
            return True
        if arg in {"-c", "--config"}:
            value = next(remaining, "")
        elif arg.startswith("--config="):
            value = arg.removeprefix("--config=")
        elif arg.startswith("-c"):
            value = arg[2:].removeprefix("=")
        else:
            if arg in _VALUE_OPTIONS:
                next(remaining, None)
            continue
        key = value.partition("=")[0].strip().strip("\"'")
        if key == "sqlite_home":
            return True
    return False


def _launch_kind(args: list[str]) -> _WindowKind | None:
    invocation = _first_positional(args)
    if invocation == "app-server":
        return "daemon"
    if invocation in _NON_TUI_COMMANDS or _EXIT_OPTIONS.intersection(args):
        return None
    return "standalone"


def _invocation_options(argv: list[str]) -> list[str]:
    return argv[1:argv.index("--")] if "--" in argv else argv[1:]


def _socket_option(args: list[str], option: str) -> Path | None:
    values = []
    remaining = iter(args)
    for arg in remaining:
        if arg == option:
            values.append(next(remaining, ""))
        elif arg.startswith(option + "="):
            values.append(arg.split("=", 1)[1])
        elif arg in _VALUE_OPTIONS:
            next(remaining, None)
    if len(values) != 1 or not values[0].startswith("unix:///") or "\0" in values[0]:
        return None
    value = values[0].removeprefix("unix://")
    path = Path(value)
    return path if str(path) == value and ".." not in path.parts else None


def process_socket(process: psutil.Process, *, listener: bool) -> Path | None:
    """Read a current native invocation's explicit filesystem socket."""
    args = _invocation_options(process.cmdline())
    kind = "daemon" if listener else "standalone"
    if _launch_kind(args) != kind:
        return None
    return _socket_option(args, "--listen" if listener else "--remote")


def _launch_source(process: psutil.Process) -> Literal["terminal", "orca", "vscode"]:
    # Limit ancestry inspection to this user's process names and executable paths.
    for _ in range(10):
        try:
            parent = process.parent()
            if parent is None or parent.uids().real != os.getuid():
                break
            bundle_parts = {part.casefold() for part in Path(parent.exe()).parts}
        except (psutil.Error, OSError):
            break
        if {"orca.app", "orca agents.app"} & bundle_parts:
            return "orca"
        if {"visual studio code.app", "visual studio code - insiders.app", "code.exe"} & bundle_parts:
            return "vscode"
        process = parent
    return "terminal"


def _launch_cwd(cwd: Path, args: list[str]) -> Path | None:
    # -C/--cd changes the session's cwd without changing the process cwd.
    for index, arg in enumerate(args):
        if arg in ("-C", "--cd") and index + 1 < len(args):
            return _directory(cwd / args[index + 1])
        if arg.startswith(("--cd=", "-C=")):
            return _directory(cwd / arg.split("=", 1)[1])
        if arg.startswith("-C") and len(arg) > 2:
            return _directory(cwd / arg[2:])
    return _directory(cwd)


@dataclass(frozen=True)
class _ProcessEvidence:
    window: CodexWindow | None = None
    writers: tuple[tuple[WriterLock, WindowTarget], ...] = ()


def _read_writer_locks(pid: int, diagnostics: set[str]) -> tuple[WriterLock, ...]:
    try:
        return writer_locks(pid)
    except (OSError, ValueError):
        diagnostics.add("writer-inspection-unavailable")
        return ()


def _confirmed_writer_locks(
    pid: int, locks: tuple[WriterLock, ...], diagnostics: set[str],
) -> tuple[WriterLock, ...]:
    confirmed = []
    for lock in locks:
        try:
            if writer_lock_still_held(pid, lock):
                confirmed.append(lock)
            else:
                diagnostics.add("writer-changed-during-scan")
        except (OSError, ValueError):
            diagnostics.add("writer-inspection-unavailable")
    return tuple(confirmed)


def _terminal_is_open(pid: int, diagnostics: set[str]) -> bool:
    try:
        return has_terminal_stdio(pid)
    except OSError:
        diagnostics.add("terminal-inspection-unavailable")
        return False


def _root_with_direct_children(
    process: psutil.Process, locks: tuple[WriterLock, ...], writers: list[tuple[WriterLock, WindowTarget]],
    sqlite_home: Path | None, diagnostics: set[str],
) -> str | None:
    if len(writers) < 2 or len(writers) != len(locks):
        return None
    if any(writer.codex_home is None or not writer.routing_known for _, writer in writers):
        return None
    # CODEX_HOME proves where the locks belong. State can be in a separate directory.
    read_root = partial(_codex_state.standalone_root, thread_ids=tuple(lock.thread_id for lock in locks))
    root = _codex_state.read(process, read_root, sqlite_home=sqlite_home, recheck_open=True)
    if root is None:
        return None
    if set(_read_writer_locks(process.pid, diagnostics)) != set(locks):
        diagnostics.add("writer-changed-during-scan")
        return None
    return root.thread_id


def _inspect_process(process: psutil.Process, diagnostics: set[str]) -> _ProcessEvidence:
    # process_iter may cache the object associated with an earlier use of this PID.
    try:
        identity = verified_process(process.pid, native=True)
    except ProcessChangedError:
        return _ProcessEvidence()
    process = identity.process
    argv = process.cmdline()
    if not argv or not native_executable(argv[0]):
        return _ProcessEvidence()
    args = _invocation_options(argv)
    kind = _launch_kind(args)
    if kind is None:
        return _ProcessEvidence()
    is_window = kind == "standalone" and _terminal_is_open(process.pid, diagnostics)
    locks = _read_writer_locks(process.pid, diagnostics)
    if not is_window and not locks:
        return _ProcessEvidence()

    cwd = None
    if kind == "standalone" and not {"--worktree", "--cloud"}.intersection(args):
        try:
            cwd = _launch_cwd(Path(process.cwd()), args)
        except (psutil.AccessDenied, OSError, RuntimeError):
            diagnostics.add("process-cwd-unavailable")
    if verified_process(process.pid, native=True) != identity:
        diagnostics.add("process-changed-during-scan")
        return _ProcessEvidence()
    try:
        paths = _paths_from_process(process, cwd)
    except (psutil.AccessDenied, OSError, RuntimeError, KeyError):
        paths = _ProcessPaths()
    source = _launch_source(process) if is_window else None

    routing_known = paths.routing_known and not _queue_uses_launch_override(args)
    unambiguous = kind == "standalone" and len({lock.thread_id for lock in locks}) == 1
    confirmed_locks = _confirmed_writer_locks(process.pid, locks, diagnostics)
    writers = []
    for lock in confirmed_locks:
        home = paths.home
        try:
            matched_home = home if home is not None and _home_matches_lock(home, lock) else None
        except OSError:
            diagnostics.add("writer-home-unavailable")
            matched_home = None
        writers.append((lock, WindowTarget(
            thread_id=lock.thread_id, pid=process.pid, process_start_token=identity.started,
            kind=kind, cwd=cwd, codex_home=matched_home, sqlite_home=paths.sqlite_home,
            routing_known=routing_known and (not paths.explicit_home or matched_home is not None),
            window_unambiguous=unambiguous,
            launch_id=paths.launch_id if kind == "daemon" else None,
            executable=Path(identity.executable) if identity.executable else None,
        )))

    has_remote = any(arg in {"--remote", "--cloud"} or arg.startswith(("--remote=", "--cloud=")) for arg in args)
    if is_window and not has_remote and not unambiguous:
        root = _root_with_direct_children(process, locks, writers, paths.sqlite_home, diagnostics)
        if root is not None:
            writers = [
                (lock, replace(writer, window_unambiguous=True) if writer.thread_id == root else writer)
                for lock, writer in writers
            ]

    window = None
    if verified_process(process.pid, native=True) != identity:
        diagnostics.add("process-changed-during-scan")
        return _ProcessEvidence()
    if source is not None and _terminal_is_open(process.pid, diagnostics):
        window = CodexWindow(
            window_id=terminal_window_id(process.pid, identity.started), pid=process.pid,
            process_start_token=identity.started,
            thread_id=None, cwd=cwd, codex_home=paths.home, launch_source=source,
            mode="standalone" if confirmed_locks or "--no-daemon" in args else "unknown",
            cwd_kind="launch" if cwd is not None else "unknown",
            reason="current-thread-unverified" if cwd is not None else "current-thread-and-workspace-unverified",
            launch_id=paths.launch_id,
            remote_socket=_socket_option(args, "--remote"),
            orca_pane=paths.orca_pane if source == "orca" and is_window and not has_remote else None,
        )
    return _ProcessEvidence(window, tuple(writers))


def _scan() -> WindowSnapshot:
    if sys.platform not in {"darwin", "linux"}:
        return WindowSnapshot(MappingProxyType({}), False, ("writer-discovery-unsupported",))
    try:
        processes = tuple(_codex_processes())
    except (psutil.Error, OSError):
        return WindowSnapshot(MappingProxyType({}), False, ("process-list-unavailable",))
    diagnostics: set[str] = set()
    holders: dict[tuple[int, int], dict[int, WindowTarget]] = defaultdict(dict)
    windows = []
    for process in processes:
        try:
            evidence = _inspect_process(process, diagnostics)
            if evidence.window is not None:
                windows.append(evidence.window)
            for lock, target in evidence.writers:
                holders[lock.device, lock.inode][target.pid] = target
        except (psutil.NoSuchProcess, ProcessLookupError):
            continue
        except ProcessChangedError:
            diagnostics.add("process-changed-during-scan")
        except (psutil.Error, OSError, RuntimeError, ValueError):
            diagnostics.add("process-inspection-unavailable")
    targets: dict[str, list[WindowTarget]] = defaultdict(list)
    for candidates in holders.values():
        if len(candidates) != 1:
            diagnostics.add("writer-owner-ambiguous")
            continue
        target = next(iter(candidates.values()))
        targets[target.thread_id].append(target)
    snapshot = MappingProxyType({sid: tuple(entries) for sid, entries in targets.items()})
    return WindowSnapshot(snapshot, not diagnostics, tuple(sorted(diagnostics)), _bind_windows(windows, snapshot))


def _bind_windows(
    windows: list[CodexWindow], targets: Mapping[str, tuple[WindowTarget, ...]],
) -> tuple[CodexWindow, ...]:
    # A daemon's loaded writers cannot identify its clients. For a local TUI,
    # require a unique, unconflicted writer in the TUI process itself.
    by_process = {
        (target.pid, target.process_start_token): target
        for candidates in targets.values() if len(candidates) == 1
        for target in candidates
        if target.kind == "standalone" and target.window_unambiguous
    }
    bound = []
    for window in windows:
        target = by_process.get((window.pid, window.process_start_token))
        if target is not None and window.remote_socket is None:
            window = replace(
                window, thread_id=target.thread_id, codex_home=target.codex_home, reason="thread-cwd-unverified",
            )
        bound.append(window)
    return tuple(bound)


def discover(*, refresh: bool = False) -> WindowSnapshot:
    """Read the current same-user Codex terminals and writers."""
    global _cached
    requested = monotonic()
    with _scan_lock:
        if _cached is None or (
            _cached[0] < requested and (refresh or requested - _cached[0] >= _CACHE_SECONDS)
        ):
            snapshot = _scan()
            _cached = monotonic(), snapshot
        return _cached[1]
