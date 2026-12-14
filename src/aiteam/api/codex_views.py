"""Which local interfaces are displaying a thread, and which project can see them."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import psutil

from aiteam.api import codex_tui_state, codex_vscode, codex_windows
from aiteam.api.codex_windows import CodexWindow, WindowSnapshot, WindowTarget
from aiteam.api.project_context import registered_directory
from aiteam.types import ChannelSessionIdentity, Project, WakeReason


def public_id(view: CodexWindow) -> str:
    """A display handle, outside the character set accepted for declared names."""
    return "window:" + hashlib.blake2s(view.window_id.encode(), digest_size=10).hexdigest()


def is_window_handle(windows: WindowSnapshot, name: str) -> bool:
    """A view can change its thread. Its display handle is never a delivery address."""
    return name.startswith("window:") and any(public_id(v) == name for v in windows.windows)


def same_binding(left: CodexWindow, right: CodexWindow) -> bool:
    """Ignore display annotations such as a workspace being refined to the thread cwd."""
    return (left.window_id, left.pid, left.process_start_token, left.thread_id, left.mode, left.codex_home) == (
        right.window_id, right.pid, right.process_start_token, right.thread_id, right.mode, right.codex_home,
    )


def selected(snapshot: WindowSnapshot, thread_id: str) -> CodexWindow | None:
    """A writer can stay loaded after a switch. Require one matching front end."""
    views = [view for view in snapshot.windows if view.thread_id == thread_id]
    writers = snapshot.targets.get(thread_id, ())
    if len(views) != 1 or len(writers) != 1:
        return None
    view, writer = views[0], writers[0]
    if view.reason == "vscode_thread_uri":
        # The editor resource can outlive navigation inside the same webview.
        return None
    if view.mode == "standalone":
        if (writer.kind != "standalone" or view.pid != writer.pid
                or view.process_start_token != writer.process_start_token):
            return None
    elif view.mode in {"daemon", "app-server"}:
        if writer.kind != "daemon":
            return None
    else:
        return None
    return view


def _same_home(left: Path, right: Path) -> bool:
    if left == right:
        return True
    try:
        return left.is_absolute() and right.is_absolute() and left.samefile(right)
    except (OSError, ValueError):
        return False


def binding_problem(thread_id: str, writer: WindowTarget, view: CodexWindow | None,
                    reported_home: Path | None, *, refresh: bool) -> WakeReason | None:
    """Validate a selected writer, front end and home together, on a worker thread.

    Selection already used the roster snapshot. Re-scan once at the actual write,
    and again only if the CLI refuses before ever queuing the first turn.
    """
    if view is None or thread_id != writer.thread_id or view.thread_id != thread_id:
        return WakeReason.CODEX_WINDOW_UNKNOWN
    if refresh:
        current = snapshot(refresh=True)
        visible = selected(current, thread_id)
        if visible is None or not same_binding(visible, view) or current.targets.get(thread_id) != (writer,):
            return WakeReason.CODEX_WINDOW_UNKNOWN
    if not writer.routing_known:
        return WakeReason.CODEX_HOME_UNKNOWN
    home = writer.home_for(reported_home)
    if home and any(source and not _same_home(source, home) for source in (reported_home, view.codex_home)):
        return WakeReason.CODEX_HOME_CONFLICT
    return None


def _thread_cwd(owner: WindowTarget) -> Path | None:
    """Read only the displayed thread's cwd in the writer's own open state database."""
    try:
        process = codex_windows.verified_process(owner.pid, owner.process_start_token).process
        paths = {Path(f.path) for f in process.open_files() if Path(f.path).name == "state_5.sqlite"}
        if len(paths) != 1:
            return None
        path = paths.pop()
        info = path.stat()
        if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode) or path.resolve(strict=True) != path:
            return None
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.05)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            row = db.execute("SELECT cwd FROM threads WHERE id = ?", (owner.thread_id,)).fetchone()
        if (row and isinstance(row[0], str) and Path(row[0]).is_absolute()
                and os.path.samestat(info, path.stat())):
            codex_windows.verified_process(owner.pid, owner.process_start_token)
            return Path(row[0])
    except (sqlite3.Error, psutil.Error, OSError, RuntimeError, ValueError):
        return None
    return None


def snapshot(*, refresh: bool = False) -> WindowSnapshot:
    """Take an on-demand snapshot on a worker thread, keeping UI and writer evidence separate."""
    native = codex_tui_state.bind(codex_windows.discover(refresh=refresh))
    # A tab URI is an initial route. Keep it out of every current-thread lookup.
    tabs = tuple(replace(tab, thread_id=None, tab_thread_id=tab.thread_id)
                 for tab in codex_vscode.read_vscode_tabs())
    return replace(native, windows=native.windows + tabs) if tabs else native


def _located(view: CodexWindow, windows: WindowSnapshot,
             known: Mapping[str, ChannelSessionIdentity]) -> CodexWindow:
    if not view.thread_id:
        return view
    owners = windows.targets.get(view.thread_id, ())
    owner = owners[0] if len(owners) == 1 else None
    if view.cwd_kind == "thread" and view.cwd:
        return view
    cwd = _thread_cwd(owner) if owner else None
    existing = known.get(view.thread_id)
    if cwd is None:
        # First sight can reserve a name using the launch directory. Rereading
        # the resulting identity cannot turn that directory into thread evidence.
        if existing and existing.cwd and Path(existing.cwd) != view.cwd:
            return replace(view, cwd=Path(existing.cwd), cwd_kind="identity")
        return view
    reason = "" if view.reason == "thread-cwd-unverified" else view.reason
    return replace(view, cwd=cwd, cwd_kind="thread", reason=reason)


def in_project(windows: WindowSnapshot, known: Mapping[str, ChannelSessionIdentity],
               projects: Sequence[Project], project_id: str) -> WindowSnapshot:
    """Prefer the thread cwd. A workspace can locate an unbound view, never a daemon process."""
    result = []
    for raw in windows.windows:
        view = _located(raw, windows, known)
        if view.cwd is None:
            continue
        project, directory = registered_directory(str(view.cwd), projects)
        if not project or project.id != project_id or directory is None:
            continue
        identity = known.get(view.thread_id or "")
        previous = known.get(view.tab_thread_id or "")
        if view.tab_thread_id and (not previous or previous.project_id != project_id):
            # Do not reveal another project's UUID via a stale tab route.
            view = replace(view, tab_thread_id=None)
        elif identity is not None and identity.project_id != project_id:
            view = replace(view, thread_id=None, reason="project_mismatch")
        result.append(replace(view, cwd=directory))
    return replace(windows, windows=tuple(result))
