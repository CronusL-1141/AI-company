"""Bind a dedicated local launch to its unique writable root."""

from __future__ import annotations

import os
import stat
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

import psutil

from aiteam.api.codex_window_locks import has_terminal_stdio, writer_lock_still_held, writer_locks
from aiteam.api.codex_windows import CodexWindow, WindowSnapshot, WindowTarget, process_socket, verified_process
from aiteam.api.session_launch.codex_transport import codex_launch_socket


@dataclass(frozen=True)
class _SocketEndpoint:
    physical: Path
    files: tuple[tuple[int, int], ...]


def _owned_directory(path: Path) -> os.stat_result:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.getuid():
        raise ValueError("Codex socket directory is not private")
    return info


def _read_endpoint(path: Path) -> _SocketEndpoint:
    # Codex advertises an alias to its kernel-bound socket in a private directory.
    directory = _owned_directory(path.parent)
    alias = path.lstat()
    physical = path.resolve(strict=True)
    protected = _owned_directory(physical.parent)
    socket = physical.lstat()
    if (alias.st_uid != os.getuid() or not (stat.S_ISLNK(alias.st_mode) or stat.S_ISSOCK(alias.st_mode))
            or socket.st_uid != os.getuid() or not stat.S_ISSOCK(socket.st_mode)
            or stat.S_IMODE(socket.st_mode) != 0o600):
        raise ValueError("Codex socket is not private")
    files = tuple((info.st_dev, info.st_ino) for info in (directory, alias, protected, socket))
    return _SocketEndpoint(physical, files)


def _verified_endpoint(view: CodexWindow, writer: WindowTarget, endpoint: Path) -> _SocketEndpoint | None:
    before = _read_endpoint(endpoint)
    client = verified_process(view.pid, view.process_start_token, native=True, live=True)
    server = verified_process(writer.pid, writer.process_start_token, native=True, live=True)
    if (process_socket(client.process, listener=False) != endpoint
            or process_socket(server.process, listener=True) != endpoint
            or client.process.environ().get("AITEAM_LAUNCH_ID") != view.launch_id
            or server.process.environ().get("AITEAM_LAUNCH_ID") != view.launch_id
            or not has_terminal_stdio(view.pid)):
        return None

    # On Darwin libproc supplies the peer's bound path. psutil returns an
    # empty raddr on Linux, so that platform cannot claim this evidence yet.
    physical = str(before.physical)
    if (not any(conn.raddr == physical for conn in client.process.net_connections("unix"))
            or not any(conn.laddr == physical for conn in server.process.net_connections("unix"))):
        return None
    locks = writer_locks(writer.pid)
    if len(locks) != 1 or locks[0].thread_id != writer.thread_id or not writer_lock_still_held(writer.pid, locks[0]):
        return None
    if (verified_process(view.pid, view.process_start_token, native=True, live=True) != client
            or verified_process(writer.pid, writer.process_start_token, native=True, live=True) != server
            or _read_endpoint(endpoint) != before):
        return None
    return before


def _bind_window(
    view: CodexWindow, writer: WindowTarget, root_cwd: Callable[[WindowTarget], Path | None],
) -> CodexWindow:
    if view.launch_id is None or view.remote_socket is None:
        return view
    try:
        endpoint = codex_launch_socket(view.launch_id)
        if view.remote_socket != endpoint:
            return view
        cwd = root_cwd(writer)
        if cwd is None:
            return view
        cwd = cwd.resolve(strict=True)
        verified = _verified_endpoint(view, writer, endpoint)
    except (OSError, RuntimeError, ValueError, psutil.Error):
        # Between discovery and verification, a window and its socket can disappear.
        return view
    if verified is None:
        return view
    return replace(
        view, thread_id=writer.thread_id, cwd=cwd, codex_home=writer.codex_home, cwd_kind="thread",
        mode="app-server", reason="dedicated-launch-root", shared_socket=endpoint, shared_socket_files=verified.files,
    )


def bind(snapshot: WindowSnapshot, root_cwd: Callable[[WindowTarget], Path | None]) -> WindowSnapshot:
    """Identify a launch's sole writable root, which can outlive its foreground view."""
    if not snapshot.complete:
        return snapshot
    clients = Counter(view.remote_socket for view in snapshot.windows if view.remote_socket is not None)
    if not clients:
        return snapshot
    writers: dict[str, list[WindowTarget]] = defaultdict(list)
    for candidates in snapshot.targets.values():
        for writer in candidates:
            if writer.kind == "daemon" and writer.launch_id is not None:
                writers[writer.launch_id].append(writer)
    windows = []
    for view in snapshot.windows:
        candidates = writers.get(view.launch_id, ()) if view.launch_id else ()
        if len(candidates) == 1 and clients[view.remote_socket] == 1:
            writer = candidates[0]
            if snapshot.targets[writer.thread_id] == (writer,):
                view = _bind_window(view, writer, root_cwd)
        windows.append(view)
    return replace(snapshot, windows=tuple(windows))
