"""Small Win32 boundary used only by the native Windows probe."""

from __future__ import annotations

import ctypes
import subprocess
from ctypes import wintypes

from probe import ProcessNotCreatedError

_NOT_CREATED = {2, 3, 5, 193, 740, 1260, 1920}


def start_process(argv: list[str], flags: int) -> subprocess.Popen:
    try:
        return subprocess.Popen(argv, executable=argv[0], shell=False, creationflags=flags)
    except OSError as error:
        if getattr(error, "winerror", None) in _NOT_CREATED:
            raise ProcessNotCreatedError(str(error)) from error
        raise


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


def desktop_available() -> bool:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    if not _active_session(kernel):
        return False
    user = ctypes.WinDLL("user32", use_last_error=True)
    open_desktop = user.OpenInputDesktop
    open_desktop.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    open_desktop.restype = wintypes.HANDLE
    close_desktop = user.CloseDesktop
    close_desktop.argtypes = (wintypes.HANDLE,)
    close_desktop.restype = wintypes.BOOL
    desktop_read_objects = 0x0001
    desktop = open_desktop(0, False, desktop_read_objects)
    if not desktop:
        return False
    thread_desktop = user.GetThreadDesktop
    thread_desktop.argtypes = (wintypes.DWORD,)
    thread_desktop.restype = wintypes.HANDLE
    get_info = user.GetUserObjectInformationW
    get_info.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                         ctypes.POINTER(wintypes.DWORD))
    get_info.restype = wintypes.BOOL

    def desktop_name(handle: int) -> str | None:
        buf = ctypes.create_unicode_buffer(256)
        size = wintypes.DWORD()
        uoi_name = 2
        return buf.value if get_info(handle, uoi_name, buf, ctypes.sizeof(buf), ctypes.byref(size)) else None

    try:
        input_name = desktop_name(desktop)
        return input_name is not None and input_name == desktop_name(thread_desktop(kernel.GetCurrentThreadId()))
    finally:
        close_desktop(desktop)


def wait_for_exit(pid: int, seconds: float) -> bool:
    """Wait for a PID reported by the disposable fixture; never signal it."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_process = kernel.OpenProcess
    open_process.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    open_process.restype = wintypes.HANDLE
    wait = kernel.WaitForSingleObject
    wait.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    wait.restype = wintypes.DWORD
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    synchronize = 0x00100000
    process = open_process(synchronize, False, pid)
    if not process:
        error = ctypes.get_last_error()
        if error == 87:  # The reported PID has already exited.
            return True
        raise ctypes.WinError(error)
    try:
        result = wait(process, int(seconds * 1000))
        if result == 0xFFFFFFFF:
            raise ctypes.WinError(ctypes.get_last_error())
        return result == 0
    finally:
        close(process)
