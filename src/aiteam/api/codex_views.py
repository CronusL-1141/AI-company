"""Which local interfaces are displaying a thread, and which project can see them."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

import psutil

from aiteam.api import _codex_state, codex_launch_binding, codex_tui_state, codex_vscode, codex_windows
from aiteam.api.codex_homes import same_storage
from aiteam.api.codex_windows import CodexWindow, WindowSnapshot, WindowTarget
from aiteam.api.project_context import existing_directory, registered_directory
from aiteam.types import ChannelSessionIdentity, HarnessId, Project, WakeReason


def _display_id(window_id: str) -> str:
    return "window:" + hashlib.blake2s(window_id.encode(), digest_size=10).hexdigest()


def terminal_public_id(pid: int, started: float) -> str:
    """Match an observed local CLI process to the terminal used at delivery time."""
    return _display_id(codex_windows.terminal_window_id(pid, started))


def public_id(view: CodexWindow) -> str:
    """A display handle, outside the character set accepted for declared names."""
    return _display_id(view.window_id)


def is_window_handle(windows: WindowSnapshot, name: str) -> bool:
    """A view can change its thread. Its display handle is never a delivery address."""
    return name.startswith("window:") and any(public_id(v) == name for v in windows.windows)


def same_binding(left: CodexWindow, right: CodexWindow) -> bool:
    """Compare the delivery evidence, including a dedicated root's workspace."""
    return _binding_identity(left) == _binding_identity(right)


def _binding_identity(view: CodexWindow) -> tuple:
    return (
        view.window_id, view.pid, view.process_start_token, view.thread_id, view.mode, view.codex_home,
        view.launch_id, view.shared_socket, view.shared_socket_files, view.orca_pane,
        view.cwd if view.shared_socket is not None else None,
    )


def _shared_launch_matches(view: CodexWindow, writer: WindowTarget) -> bool:
    return view.shared_socket is None or (view.launch_id is not None and view.launch_id == writer.launch_id)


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
        if writer.kind != "daemon" or not _shared_launch_matches(view, writer):
            return None
    else:
        return None
    return view


@dataclass(frozen=True)
class BindingProblem:
    reason: WakeReason
    detail: str = ""


def binding_problem(thread_id: str, writer: WindowTarget, view: CodexWindow | None,
                    reported_home: Path | None, *, refresh: bool) -> BindingProblem | None:
    """Validate a selected writer, front end and home together, on a worker thread.

    Selection already used the roster snapshot. Re-scan once at the actual write,
    and again only if the CLI refuses before ever queuing the first turn.
    """
    if view is None or thread_id != writer.thread_id or view.thread_id != thread_id:
        return BindingProblem(WakeReason.CODEX_WINDOW_UNKNOWN)
    if not _shared_launch_matches(view, writer):
        return BindingProblem(WakeReason.CODEX_WINDOW_UNKNOWN)
    if refresh:
        current = snapshot(refresh=True)
        visible = selected(current, thread_id)
        if visible is None or not same_binding(visible, view) or current.targets.get(thread_id) != (writer,):
            return BindingProblem(WakeReason.CODEX_WINDOW_UNKNOWN)
        if view.unregistered_thread_cwd is not None:
            native_cwd = _thread_cwd(writer, standalone_root=True)
            if (native_cwd is None or existing_directory(str(native_cwd)) != view.unregistered_thread_cwd
                    or view.cwd is None or existing_directory(str(view.cwd)) != view.cwd):
                return BindingProblem(WakeReason.CODEX_WINDOW_UNKNOWN)
    if not writer.routing_known:
        return BindingProblem(WakeReason.CODEX_HOME_UNKNOWN)
    home = writer.home_for(reported_home)
    if home:
        origin = "持锁进程" if writer.codex_home else "根钩子"
        for source, path in (("根钩子", reported_home), ("窗口", view.codex_home)):
            if path and not same_storage(home, path, sqlite_home=writer.sqlite_home):
                return BindingProblem(WakeReason.CODEX_HOME_CONFLICT, f"{origin} {str(home)!r}，{source} {str(path)!r}")
    return None


def _thread_cwd(owner: WindowTarget, *, launch_root: bool = False, standalone_root: bool = False) -> Path | None:
    """Read the thread directory using the same writer evidence as root selection."""
    native = standalone_root or owner.kind == "standalone"
    try:
        identity = codex_windows.verified_process(owner.pid, owner.process_start_token, native=native)
        if standalone_root:
            query_root = partial(_codex_state.standalone_root, thread_ids=(owner.thread_id,))
            root = _codex_state.read(identity.process, query_root, writer=owner)
            cwd = root.cwd if root else None
        else:
            query_cwd = partial(_codex_state.thread_cwd, thread_id=owner.thread_id, launch_root=launch_root)
            cwd = _codex_state.read(identity.process, query_cwd, writer=owner)
        if cwd is not None and (
            codex_windows.verified_process(owner.pid, owner.process_start_token, native=native) == identity
        ):
            return cwd
    except (psutil.Error, OSError, RuntimeError, ValueError):
        return None
    return None


def snapshot(*, refresh: bool = False) -> WindowSnapshot:
    """Take an on-demand snapshot on a worker thread, keeping UI and writer evidence separate."""
    native = codex_tui_state.bind(codex_windows.discover(refresh=refresh))
    native = codex_launch_binding.bind(native, partial(_thread_cwd, launch_root=True))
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


def _historical_root_directory(
    view: CodexWindow, windows: WindowSnapshot, identity: ChannelSessionIdentity | None, projects: list[Project],
) -> tuple[Project, Path] | None:
    if (view.cwd_kind != "thread" or view.mode != "standalone" or view.thread_id is None
            or view.remote_socket is not None or view.shared_socket is not None
            or identity is None or identity.harness != HarnessId.CODEX or identity.session_id != view.thread_id
            or selected(windows, view.thread_id) is None):
        return None
    project, directory = registered_directory(identity.cwd, projects)
    if project is None or project.id != identity.project_id or directory is None:
        return None
    [owner] = windows.targets[view.thread_id]
    if (owner.codex_home is not None and owner.routing_known and owner.window_unambiguous
            and _thread_cwd(owner, standalone_root=True) == view.cwd):
        return project, directory
    return None


def in_project(windows: WindowSnapshot, known: Mapping[str, ChannelSessionIdentity],
               projects: list[Project], project_id: str) -> WindowSnapshot:
    """Prefer the thread cwd. A workspace can locate an unbound view, never a daemon process."""
    result = []
    for raw in windows.windows:
        view = _located(raw, windows, known)
        if view.cwd is None:
            continue
        project, directory = registered_directory(str(view.cwd), projects)
        identity = known.get(view.thread_id or "")
        if project is None and directory is not None:
            historical = _historical_root_directory(view, windows, identity, projects)
            if historical is not None:
                view = replace(view, cwd_kind="identity", unregistered_thread_cwd=directory)
                project, directory = historical
        if not project or project.id != project_id or directory is None:
            continue
        previous = known.get(view.tab_thread_id or "")
        if view.tab_thread_id and (not previous or previous.project_id != project_id):
            # Do not reveal another project's UUID via a stale tab route.
            view = replace(view, tab_thread_id=None)
        elif identity is not None and identity.project_id != project_id:
            view = replace(view, thread_id=None, reason="project_mismatch", shared_socket=None, shared_socket_files=())
        result.append(replace(view, cwd=directory))
    return replace(windows, windows=tuple(result))
