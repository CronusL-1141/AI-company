"""Cross-process locks for service ownership and atomic publication. Standard library only."""

from __future__ import annotations

import errno
import functools
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

_RETRY_S = 0.02
# Windows locks byte ranges and refuses other processes reads of locked bytes: the lock
# is one byte past 4 GiB, so the holder's process id at the start stays readable.
_WINDOWS_LOCK_OFFSET_HIGH = 1


def try_lock(fd: int, *, exclusive: bool) -> bool:
    """Lock *fd* without waiting; False when another process holds a conflicting lock."""
    if os.name == "nt":
        return _windows_lock(fd, exclusive=exclusive)
    import fcntl

    try:
        fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
            return False
        raise
    return True


def _unlock(fd: int) -> None:
    if os.name == "nt":
        _windows_unlock(fd)
        return
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_UN)


# LockFileEx flags and the error a lock held elsewhere gives.
_LOCKFILE_FAIL_IMMEDIATELY = 0x1
_LOCKFILE_EXCLUSIVE_LOCK = 0x2
_ERROR_LOCK_VIOLATION = 33


@functools.cache
def _windows_api():
    """kernel32 with LockFileEx / UnlockFileEx typed, and the OVERLAPPED structure.
    A lock belongs to the handle that took it: child processes, which do not inherit
    the handle, never hold it."""
    import ctypes
    from ctypes import wintypes

    class Overlapped(ctypes.Structure):
        _fields_ = [("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p),
                    ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD),
                    ("hEvent", wintypes.HANDLE)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                    wintypes.DWORD, ctypes.POINTER(Overlapped)]
    kernel32.UnlockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                                      wintypes.DWORD, ctypes.POINTER(Overlapped)]
    return kernel32, Overlapped


def _windows_lock(fd: int, *, exclusive: bool) -> bool:
    import ctypes
    import msvcrt

    kernel32, overlapped = _windows_api()
    flags = _LOCKFILE_FAIL_IMMEDIATELY | (_LOCKFILE_EXCLUSIVE_LOCK if exclusive else 0)
    region = overlapped(OffsetHigh=_WINDOWS_LOCK_OFFSET_HIGH)
    if kernel32.LockFileEx(msvcrt.get_osfhandle(fd), flags, 0, 1, 0, ctypes.byref(region)):
        return True
    error = ctypes.get_last_error()
    if error == _ERROR_LOCK_VIOLATION:
        return False
    raise ctypes.WinError(error)


def _windows_unlock(fd: int) -> None:
    import ctypes
    import msvcrt

    kernel32, overlapped = _windows_api()
    region = overlapped(OffsetHigh=_WINDOWS_LOCK_OFFSET_HIGH)
    if not kernel32.UnlockFileEx(msvcrt.get_osfhandle(fd), 0, 1, 0, ctypes.byref(region)):
        raise ctypes.WinError(ctypes.get_last_error())


@contextmanager
def lock_file(path: Path, *, patience: float) -> Iterator[int | None]:
    """The descriptor of *path*, locked exclusively; None when another process kept it
    locked for *patience* seconds. Descriptors from os.open are not inherited."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
    try:
        deadline = time.monotonic() + patience
        while not try_lock(fd, exclusive=True):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                yield None
                return
            time.sleep(min(_RETRY_S, remaining))
        yield fd
    finally:
        os.close(fd)


def wait_for_release(path: Path, *, patience: float) -> None:
    """Let an in-flight publisher finish without creating a file on a read path."""
    deadline = time.monotonic() + patience
    while lock_held(path):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("an update still holds the lock")
        time.sleep(min(_RETRY_S, remaining))


def lock_held(path: Path) -> bool:
    """Probe an existing exclusive lock without creating the file or waiting."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        if not try_lock(fd, exclusive=False):
            return True
        _unlock(fd)
        return False
    finally:
        os.close(fd)
