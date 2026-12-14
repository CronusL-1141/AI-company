"""Read Codex editor tabs from the user's optional local VS Code extension."""

from __future__ import annotations

import json
import os
import re
import socket
import stat
import struct
import sys
from pathlib import Path
from time import monotonic

import psutil

from aiteam.api.codex_windows import CodexWindow, verified_process
from aiteam.services import managed_paths

_ENDPOINT = re.compile(r"([1-9][0-9]{0,9})-([0-9a-f]{16})\.sock")
_THREAD = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
_TIMEOUT = 0.25
_MAX_SNAPSHOT = 1024 * 1024
_TAB_REASONS = {
    "thread-uri": "vscode_thread_uri",
    "unbound-editor": "vscode_unbound_editor",
    "unclassified-panel": "vscode_unclassified_panel",
}


def read_vscode_tabs(directory: Path | None = None) -> tuple[CodexWindow, ...]:
    """Return current local editor evidence. A thread URI is an editor binding."""
    if sys.platform not in {"darwin", "linux"}:
        return ()
    uid = os.getuid()
    if directory is None:
        directory = Path(os.environ.get("AITEAM_VSCODE_SOCKET_DIR", f"/tmp/aiteam-vscode-{uid}"))
    if not directory.is_absolute() or ".." in directory.parts:
        return ()
    try:
        managed_paths.check(directory.parent, directory)
        info = directory.stat()
        if info.st_uid != uid or not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700:
            return ()
        endpoints = sorted(directory.iterdir())
        managed_paths.check(directory.parent, directory)
        if not os.path.samestat(info, directory.stat()):
            return ()
    except OSError:
        return ()
    rows = []
    for endpoint in endpoints:
        entry = _ENDPOINT.fullmatch(endpoint.name)
        if entry is None:
            continue
        try:
            rows.extend(_read_endpoint(endpoint, int(entry[1]), entry[2], uid))
        except (OSError, ValueError, psutil.Error):
            continue
    return tuple(rows)


def _read_endpoint(endpoint: Path, pid: int, session: str, uid: int) -> tuple[CodexWindow, ...]:
    managed_paths.check(endpoint.parent, endpoint)
    info = endpoint.stat()
    if info.st_uid != uid or not stat.S_ISSOCK(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
        return ()
    started = verified_process(pid, live=True).started
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(_TIMEOUT)
        connection.connect(os.fspath(endpoint))
        if _peer_pid(connection) != pid:
            return ()
        data = _read_snapshot(connection)
    managed_paths.check(endpoint.parent, endpoint)
    verified_process(pid, started, live=True)
    if not os.path.samestat(info, endpoint.stat()):
        return ()
    return _parse_snapshot(data, pid, session, started)


def _peer_pid(connection: socket.socket) -> int:
    if sys.platform == "darwin":
        # Darwin sys/un.h: SOL_LOCAL=0 and LOCAL_PEERPID=2 return a pid_t.
        return connection.getsockopt(0, 2)
    size = struct.calcsize("iII")
    pid, _, _ = struct.unpack("iII", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size))
    return pid


def _read_snapshot(connection: socket.socket) -> object:
    remaining = _MAX_SNAPSHOT
    deadline = monotonic() + _TIMEOUT
    chunks = []
    while remaining >= 0:
        timeout = deadline - monotonic()
        if timeout <= 0:
            raise TimeoutError("VS Code bridge did not finish the snapshot")
        connection.settimeout(timeout)
        part = connection.recv(min(65536, remaining + 1))
        if not part:
            return json.loads(b"".join(chunks))
        chunks.append(part)
        remaining -= len(part)
    raise ValueError("VS Code bridge snapshot is too large")


def _parse_snapshot(data: object, pid: int, session: str, started: float) -> tuple[CodexWindow, ...]:
    if not isinstance(data, dict) or type(data.get("protocol")) is not int or data["protocol"] != 1:
        return ()
    if type(data.get("pid")) is not int or data["pid"] != pid or data.get("session") != session:
        return ()
    if not isinstance(data.get("tabs"), list):
        return ()
    root = _workspace_root(data.get("workspaceRoot"))
    slots: set[int] = set()
    rows = []
    for tab in data["tabs"]:
        if not isinstance(tab, dict):
            return ()
        slot, source, thread_id, active = (tab.get(key) for key in ("slot", "source", "threadId", "active"))
        if type(slot) is not int or slot <= 0 or slot in slots or type(active) is not bool:
            return ()
        slots.add(slot)
        if not isinstance(source, str) or source not in _TAB_REASONS:
            return ()
        if source == "thread-uri":
            if not isinstance(thread_id, str) or _THREAD.fullmatch(thread_id) is None:
                return ()
        elif thread_id is not None:
            return ()
        elif root is None:
            continue
        rows.append(CodexWindow(
            window_id=f"vscode:{pid}:{session}:{slot}", pid=pid, process_start_token=started,
            thread_id=thread_id, cwd=root, codex_home=None, launch_source="vscode", mode="app-server",
            cwd_kind="workspace" if root else "unknown", reason=_TAB_REASONS[source], active=active,
        ))
    return tuple(rows)


def _workspace_root(value: object) -> Path | None:
    if not isinstance(value, str) or "\0" in value or not Path(value).is_absolute():
        return None
    try:
        root = Path(value).resolve(strict=True)
        return root if stat.S_ISDIR(root.stat().st_mode) else None
    except (OSError, RuntimeError):
        return None
