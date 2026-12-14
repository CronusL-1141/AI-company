"""Bind the thread explicitly identified by a participating local terminal."""

from __future__ import annotations

import os
import re
import stat
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path

import psutil

from aiteam import executables
from aiteam.api.codex_window_locks import (
    WRITER_LOCK_DIR,
    has_terminal_stdio,
    writer_lock_still_held,
    writer_locks,
)
from aiteam.api.codex_windows import CodexWindow, WindowSnapshot, WindowTarget, verified_process
from aiteam.paths import CODEX_DEFAULT_HOME
from aiteam.services import managed_paths

# tmux's format parser also uses braces. Repeat POSIX regex atoms literally.
_HEX = "[0-9a-f]"
_PREFIX_WIDTHS = (8, 4, 4, 4, 5)
_UUID_WIDTHS = (8, 4, 4, 4, 12)
TITLE_PATTERN = (
    "^" + "-".join(_HEX * width for width in _PREFIX_WIDTHS)
    + "[.][.][.] [|] " + "-".join(_HEX * width for width in _UUID_WIDTHS) + "$"
)
_TITLE = re.compile(TITLE_PATTERN)
_DAEMON_SOCKET = Path("app-server-control/app-server-control.sock")
_PANE_ID = re.compile(r"%[0-9]+")
_OPT_IN = "@aiteam_codex_presence"
_TMUX_FORMAT = (
    "#{pid}\t#{pane_id}\t#{pane_pid}\t"
    "#{?#{==:#{" + _OPT_IN + "},1},#{?#{m/r:" + TITLE_PATTERN + ",#{pane_title}},#{pane_title},},}"
)
_TIMEOUT = 0.4
_UNAVAILABLE = (OSError, RuntimeError, ValueError, psutil.Error, subprocess.SubprocessError)


@dataclass(frozen=True)
class _Pane:
    socket: Path
    server_pid: int
    pane_id: str


def _matching_writer(
    snapshot: WindowSnapshot, view: CodexWindow, home: Path, prefix: str, thread_id: str,
) -> WindowTarget | None:
    matching = [
        target for sid, targets in snapshot.targets.items() if sid.startswith(prefix)
        for target in targets if target.codex_home in (home, None)
    ]
    if len(matching) != 1 or len(snapshot.targets.get(thread_id, ())) != 1:
        return None
    target = matching[0]
    if target.thread_id != thread_id or target.codex_home != home:
        return None
    if target.kind == "standalone" and (target.pid, target.process_start_token) != (
        view.pid, view.process_start_token,
    ):
        return None
    if target.kind == "daemon" and view.mode == "standalone":
        return None
    return target


def _verify_writer(target: WindowTarget, home: Path) -> bool:
    process = verified_process(target.pid, target.process_start_token, native=True).process
    if target.kind == "daemon" and not _bound_to_endpoint(process, home / _DAEMON_SOCKET):
        return False
    path = home / WRITER_LOCK_DIR / f"{target.thread_id}.lock"
    matches = [lock for lock in writer_locks(target.pid) if lock.path == path and lock.thread_id == target.thread_id]
    if len(matches) != 1 or not writer_lock_still_held(target.pid, matches[0]):
        return False
    managed_paths.check(home, path)
    info = path.stat()
    verified_process(target.pid, target.process_start_token, native=True)
    return matches[0].same_file(info) and info.st_uid == os.getuid()


def _bound_to_endpoint(process: psutil.Process, endpoint: Path) -> bool:
    paths = {str(endpoint), str(endpoint.resolve())}
    return any(connection.laddr in paths for connection in process.net_connections("unix"))


def _terminal_home(terminal: psutil.Process, reported_home: Path | None) -> Path | None:
    if reported_home is not None:
        return reported_home
    environment = terminal.environ()
    explicit = environment.get("CODEX_HOME")
    login_home = environment.get("HOME", "")
    del environment
    if explicit or not Path(login_home).is_absolute():
        return None
    root = Path(CODEX_DEFAULT_HOME.replace("~", login_home, 1)).resolve(strict=True)
    info = root.stat()
    return root if stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() else None


def bind_title(snapshot: WindowSnapshot, view: CodexWindow, title: str) -> CodexWindow:
    """Bind a title read from a verified, explicitly participating local window."""
    if not snapshot.complete or not _TITLE.fullmatch(title):
        return view
    shortened, thread_id = title.split(" | ", 1)
    prefix = shortened.removesuffix("...")
    if not thread_id.startswith(prefix):
        return view
    try:
        terminal = verified_process(view.pid, view.process_start_token, native=True).process
        if any(arg == "--cloud" or arg.startswith(("--remote", "--cloud=")) for arg in terminal.cmdline()[1:]):
            return view
        home = _terminal_home(terminal, view.codex_home)
        if home is None or not has_terminal_stdio(view.pid):
            return view
        target = _matching_writer(snapshot, view, home, prefix, thread_id)
        if target is None or not _verify_writer(target, home):
            return view
        verified_process(view.pid, view.process_start_token, native=True)
    except _UNAVAILABLE:
        return view
    return replace(view, thread_id=thread_id, mode=target.kind, codex_home=home, reason="thread-cwd-unverified")


def _pane_of(process: psutil.Process) -> _Pane | None:
    environment = process.environ()
    tmux = environment.get("TMUX", "")
    pane_id = environment.get("TMUX_PANE", "")
    del environment
    fields = tmux.rsplit(",", 2)
    if len(fields) != 3 or not _PANE_ID.fullmatch(pane_id):
        return None
    path, pid, _ = fields
    socket_path = Path(path)
    if not socket_path.is_absolute() or ".." in socket_path.parts or not pid.isascii() or not pid.isdecimal():
        return None
    return _Pane(socket_path, int(pid), pane_id)


def _socket_info(path: Path) -> os.stat_result:
    managed_paths.check(path.parent, path)
    info = path.stat()
    parent = path.parent.stat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError("tmux socket is not owned by the user")
    if parent.st_uid != os.getuid() or parent.st_mode & 0o022:
        raise ValueError("tmux socket parent allows other writers")
    return info


def _tmux_server_start(pane: _Pane) -> float:
    identity = verified_process(pane.server_pid)
    process = identity.process
    if Path(process.exe()).name != "tmux" or not _bound_to_endpoint(process, pane.socket):
        raise ValueError("tmux server process changed")
    return identity.started


def _tmux_command(binary: Path, pane: _Pane, command: str, *args: str) -> str:
    result = subprocess.run(
        [str(binary), "-S", str(pane.socket), "-f", os.devnull, command, "-t", pane.pane_id, *args],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        encoding="ascii", timeout=_TIMEOUT, check=True,
    )
    return result.stdout.removesuffix("\n")


def _enabled(binary: Path, pane: _Pane) -> bool:
    # Without -A, tmux reads only the pane's own value, not inherited options.
    return _tmux_command(binary, pane, "show-options", "-p", "-q", "-v", _OPT_IN) == "1"


def _read_pane_title(binary: Path, view: CodexWindow) -> str | None:
    process = verified_process(view.pid, view.process_start_token, native=True).process
    pane = _pane_of(process)
    if pane is None:
        return None
    owned_socket = _socket_info(pane.socket)
    server_started = _tmux_server_start(pane)
    if not _enabled(binary, pane):
        return None
    result = _tmux_command(binary, pane, "display-message", "-p", _TMUX_FORMAT)
    fields = result.split("\t", 3)
    if len(fields) != 4 or fields[:3] != [str(pane.server_pid), pane.pane_id, str(view.pid)]:
        return None
    if not _enabled(binary, pane) or not os.path.samestat(owned_socket, _socket_info(pane.socket)):
        return None
    if _tmux_server_start(pane) != server_started:
        return None
    if _pane_of(verified_process(view.pid, view.process_start_token, native=True).process) != pane:
        return None
    return fields[3] if _TITLE.fullmatch(fields[3]) else None


def bind(snapshot: WindowSnapshot) -> WindowSnapshot:
    """Read title metadata only for same-user, opted-in tmux panes."""
    if not snapshot.complete or not snapshot.windows:
        return snapshot
    binary = executables.find("tmux")
    if binary is None:
        return snapshot
    windows = []
    for view in snapshot.windows:
        title = None
        if view.launch_source == "terminal" and view.thread_id is None:
            try:
                title = _read_pane_title(binary, view)
            except _UNAVAILABLE:
                pass
        windows.append(bind_title(snapshot, view, title) if title is not None else view)
    return replace(snapshot, windows=tuple(windows))
