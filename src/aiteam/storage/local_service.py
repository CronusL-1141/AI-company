"""The coordination files beside a database (docs/shared-local-service-design.md 4.2).

A database has at most one API process. That process holds the database's service
lock, an operating-system lock on a file beside the database, from the first step of
its startup until it exits; the system drops it when the process dies, so it has no
expiry and nothing to clean up. A second API process does not get it and exits
before it opens the database. A client probes it without blocking: held means the
database's service is there, however slowly it answers.

The service record (``api-runtime.json``, one entry per database file of the
directory) says where the database's service was last reachable. The service
publishes it once it answers; it stays when the service stops, so a database that
never had an address is told apart from one whose port file is gone.

Both sit in the directory of the database file itself, symbolic links resolved: every
starter and client derives that key from the database, never from a temporary
directory. Neither file is ever deleted: a lock file unlinked while held would let
the next opener lock a new file.
"""

from __future__ import annotations

import errno
import functools
import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from aiteam.atomic_write import write_text_atomically

RECORD_NAME = "api-runtime.json"
_LOCK_SUFFIX = ".service.lock"
# Serializes rewrites of the record by the services of the directory's databases.
_RECORD_LOCK = RECORD_NAME + ".lock"
# A client's probe holds the lock, shared, for an instant. An API starting in that
# instant keeps trying this long before it concludes another process serves the database.
LOCK_PATIENCE_S = 1.0
_RETRY_S = 0.02
# Windows locks byte ranges and refuses other processes reads of locked bytes: the lock
# is one byte past 4 GiB, so the holder's process id at the start stays readable.
_WINDOWS_LOCK_OFFSET_HIGH = 1


class ServiceRefused(RuntimeError):  # noqa: N818 - the condition, as the design names it
    """This process may not be the database's service; it exits without opening the database."""


class ServiceLockHeld(ServiceRefused):  # noqa: N818 - the condition, as the design names it
    """Another process holds the database's service lock."""

    def __init__(self, database: Path, holder: int | None) -> None:
        who = f"进程 {holder}" if holder else "另一个进程"
        super().__init__(f"数据库 {database} 已有本机服务在运行（{who}），本进程退出。")
        self.database = database
        self.holder = holder


class ServiceRecordUnreadable(RuntimeError):  # noqa: N818 - the condition, as the design names it
    """The service record exists but cannot be read: whether the database had an address is unknown."""


def _real(database: Path) -> Path:
    """The database file itself: the key both files are derived from."""
    return database.expanduser().resolve()


def service_lock_path(database: Path) -> Path:
    """The service lock file of *database* (``aiteam.db.service.lock``)."""
    real = _real(database)
    return real.with_name(real.name + _LOCK_SUFFIX)


def service_record_path(database: Path) -> Path:
    """The service record of *database*'s directory (``api-runtime.json``)."""
    return _real(database).parent / RECORD_NAME


# --- the operating-system lock -------------------------------------------------------

def _try_lock(fd: int, *, exclusive: bool) -> bool:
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
def _locked(path: Path, *, patience: float) -> Iterator[int | None]:
    """The descriptor of *path*, locked exclusively; None when another process kept it
    locked for *patience* seconds. Descriptors from os.open are not inherited."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
    try:
        deadline = time.monotonic() + patience
        while not _try_lock(fd, exclusive=True):
            if time.monotonic() >= deadline:
                yield None
                return
            time.sleep(_RETRY_S)
        yield fd
    finally:
        os.close(fd)


# --- the service lock -------------------------------------------------------------------

@contextmanager
def hold_service_lock(database: Path) -> Iterator[None]:
    """Hold *database*'s service lock for the block: the API process's whole life.

    Raises ServiceLockHeld when another process holds it, having opened nothing but
    the lock file. The holder writes its process id into the file for that message.
    """
    path = service_lock_path(database)
    with _locked(path, patience=LOCK_PATIENCE_S) as fd:
        if fd is None:
            raise ServiceLockHeld(database, _lock_holder(path))
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        yield


def _lock_holder(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None  # Read in the instant between the holder's lock and its write.


def service_running(database: Path) -> bool:
    """Whether a process holds *database*'s service lock: one shared probe, never waiting."""
    try:
        fd = os.open(service_lock_path(database), os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        if not _try_lock(fd, exclusive=False):
            return True
        _unlock(fd)
        return False
    finally:
        os.close(fd)


# --- the service record -----------------------------------------------------------------

def _read_record(path: Path) -> dict:
    try:
        records = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ServiceRecordUnreadable(f"无法读取服务记录 {path}：{exc}") from exc
    if not isinstance(records, dict) or not all(isinstance(entry, dict) for entry in records.values()):
        raise ServiceRecordUnreadable(f"服务记录 {path} 的格式无法识别")
    return records


def published_address(database: Path) -> str | None:
    """The base URL *database*'s service last published (as ``aiteam.paths.api_url_for``
    spells one), or None when no service of it ever did. Raises ServiceRecordUnreadable when the record
    is there but unreadable: the history is then unknown, not empty."""
    path = service_record_path(database)
    url = _read_record(path).get(_real(database).name, {}).get("url")
    if url is not None and (not isinstance(url, str) or not url):
        raise ServiceRecordUnreadable(f"服务记录 {path} 里数据库 {database} 的地址无法识别")
    return url


def publish_address(database: Path, url: str) -> None:
    """Record that *database*'s service answers at *url*, with this process as the
    publisher. Called by the service lock's holder; keeps every other field and every
    other database's entry."""
    path = service_record_path(database)
    with _locked(path.with_name(_RECORD_LOCK), patience=5.0) as fd:
        if fd is None:
            raise TimeoutError(f"服务记录 {path} 一直被别的进程改写")
        records = _read_record(path)
        name = _real(database).name
        records[name] = {**records.get(name, {}), "url": url, "port": urlsplit(url).port, "pid": os.getpid()}
        write_text_atomically(path, json.dumps(records, ensure_ascii=False, indent=2) + "\n", fsync=True)
