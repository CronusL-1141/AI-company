"""Open a system terminal from an interactive Windows desktop."""

from __future__ import annotations

import contextlib
import ctypes
import os
import subprocess
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from aiteam import executables
from aiteam.services import managed_paths
from aiteam.session_env import scrub_session_env

_CREATE_NEW_CONSOLE = 0x00000010
# CreateProcessW errors that establish the target did not start.
_NOT_CREATED = {2, 3, 5, 193, 740, 1260, 1920}


@dataclass(frozen=True)
class Terminal:
    wt: Path | None

    def start(self, entry: tuple[str, str, str], deadline: float) -> str:
        # Native executables receive a Windows argv command line. Avoid wrappers
        # that would send it through cmd.exe or PowerShell.
        if PureWindowsPath(entry[0]).suffix.lower() != ".exe" or '"' in entry[0]:
            return "unavailable"
        candidates = [(entry, _CREATE_NEW_CONSOLE)]
        if self.wt is not None:
            candidates.insert(0, ((str(self.wt), "-w", "new", "new-tab", *entry), 0))
        env = scrub_session_env()
        for key in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "CLAUDE_PLUGIN_ROOT"):
            env.pop(key, None)
        for command, flags in candidates:
            if time.monotonic() >= deadline:
                return "unavailable"
            try:
                _create_process(command, flags, env)
            except OSError as error:
                if getattr(error, "winerror", None) not in _NOT_CREATED:
                    return "unknown"
            else:
                return "sent"
        return "unavailable"


def _create_process(argv: tuple[str, ...], flags: int, env: dict[str, str]) -> None:
    from _winapi import CloseHandle, CreateProcess

    process, thread, _, _ = CreateProcess(
        argv[0], subprocess.list2cmdline(argv), None, None, False, flags, env, None,
        subprocess.STARTUPINFO(),
    )
    # The creation receipt is already known. Neither waiting on the handles nor
    # retaining them is needed to keep the child alive.
    for handle in (thread, process):
        with contextlib.suppress(OSError):
            CloseHandle(handle)


def _outside_job(kernel: ctypes.WinDLL) -> bool:
    current = kernel.GetCurrentProcess
    current.argtypes = ()
    current.restype = wintypes.HANDLE
    in_job = kernel.IsProcessInJob
    in_job.argtypes = (wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL))
    in_job.restype = wintypes.BOOL
    result = wintypes.BOOL()
    # An unverified job may close every child when the API stops.
    return bool(in_job(current(), None, ctypes.byref(result)) and not result.value)


def _active_session(kernel: ctypes.WinDLL) -> bool:
    session = wintypes.DWORD()
    current_session = kernel.ProcessIdToSessionId
    current_session.argtypes = (wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
    current_session.restype = wintypes.BOOL
    if not current_session(kernel.GetCurrentProcessId(), ctypes.byref(session)) or session.value == 0:
        return False

    wts = ctypes.WinDLL("wtsapi32", use_last_error=True)
    query = wts.WTSQuerySessionInformationW
    query.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.c_int,
                      ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD))
    query.restype = wintypes.BOOL
    free = wts.WTSFreeMemory
    free.argtypes = (ctypes.c_void_p,)
    free.restype = None
    state = ctypes.c_void_p()
    size = wintypes.DWORD()
    wts_connect_state = 8
    if not query(None, session, wts_connect_state, ctypes.byref(state), ctypes.byref(size)):
        return False
    try:
        wts_active = 0
        return (state.value is not None and size.value == ctypes.sizeof(ctypes.c_int)
                and ctypes.cast(state, ctypes.POINTER(ctypes.c_int))[0] == wts_active)
    finally:
        free(state)


def _on_input_desktop(kernel: ctypes.WinDLL) -> bool:
    user = ctypes.WinDLL("user32", use_last_error=True)
    open_desktop = user.OpenInputDesktop
    open_desktop.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    open_desktop.restype = wintypes.HANDLE
    close_desktop = user.CloseDesktop
    close_desktop.argtypes = (wintypes.HANDLE,)
    close_desktop.restype = wintypes.BOOL
    thread_desktop = user.GetThreadDesktop
    thread_desktop.argtypes = (wintypes.DWORD,)
    thread_desktop.restype = wintypes.HANDLE
    name = user.GetUserObjectInformationW
    name.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                     ctypes.POINTER(wintypes.DWORD))
    name.restype = wintypes.BOOL

    def desktop_name(handle: int) -> str | None:
        buffer = ctypes.create_unicode_buffer(256)
        size = wintypes.DWORD()
        uoi_name = 2
        if name(handle, uoi_name, buffer, ctypes.sizeof(buffer), ctypes.byref(size)):
            return buffer.value
        return None

    desktop_read_objects = 0x0001
    active = open_desktop(0, False, desktop_read_objects)
    if not active:
        return False
    try:
        active_name = desktop_name(active)
        return active_name is not None and active_name == desktop_name(
            thread_desktop(kernel.GetCurrentThreadId()),
        )
    finally:
        close_desktop(active)


def _has_desktop() -> bool:
    try:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        return _outside_job(kernel) and _active_session(kernel) and _on_input_desktop(kernel)
    except OSError:
        return False


def _is_wt(path: Path) -> bool:
    # Store execution aliases are reparse points, including zero-byte links.
    # Keep the alias path intact for CreateProcessW to resolve.
    try:
        return managed_paths.is_app_execution_alias(path) or executables.is_executable(path)
    except OSError:
        return False


def _find_wt() -> Path | None:
    directories = [Path(directory) for directory in executables.search_path().split(os.pathsep) if directory]
    appdata = Path(os.environ.get("LOCALAPPDATA", ""))
    if appdata.is_absolute():
        directories.append(appdata / "Microsoft" / "WindowsApps")
    for directory in directories:
        candidate = directory / "wt.exe"
        if _is_wt(candidate):
            return candidate
    return None


def prepare(deadline: float) -> Terminal | None:
    if time.monotonic() >= deadline or not _has_desktop():
        return None
    return Terminal(_find_wt())
