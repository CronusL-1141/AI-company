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
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from aiteam.api_port import loopback_address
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


def service_lock_path(database: Path) -> Path:
    """The service lock file of *database* (``aiteam.db.service.lock``)."""
    from aiteam.database_path import resolve_database

    real = resolve_database(database)
    return real.with_name(real.name + _LOCK_SUFFIX)


def service_record_path(database: Path) -> Path:
    """The service record of *database*'s directory (``api-runtime.json``)."""
    from aiteam.database_path import resolve_database

    return resolve_database(database).parent / RECORD_NAME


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
def lock_file(path: Path, *, patience: float) -> Iterator[int | None]:
    """The descriptor of *path*, locked exclusively; None when another process kept it
    locked for *patience* seconds. Descriptors from os.open are not inherited."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
    try:
        deadline = time.monotonic() + patience
        while not _try_lock(fd, exclusive=True):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                yield None
                return
            time.sleep(min(_RETRY_S, remaining))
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
    with lock_file(path, patience=LOCK_PATIENCE_S) as fd:
        if fd is None:
            raise ServiceLockHeld(database, _lock_holder(path))
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        yield


def _lock_holder(path: Path) -> int | None:
    try:
        pid = int(path.read_text(encoding="ascii").strip())
        return pid if pid > 0 else None
    except (OSError, ValueError):
        return None  # Read in the instant between the holder's lock and its write.


def service_running(database: Path) -> bool:
    """Whether a process holds *database*'s service lock: one shared probe, never waiting."""
    return lock_held(service_lock_path(database))


def service_owner(database: Path) -> int | None:
    """The PID written by the holder of the service lock, if readable."""
    path = service_lock_path(database)
    return _lock_holder(path) if lock_held(path) else None


def lock_held(path: Path) -> bool:
    """Probe an existing exclusive lock without creating the file or waiting."""
    try:
        fd = os.open(path, os.O_RDONLY)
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

def read_directory_records(directory: Path) -> dict[str, dict]:
    """Read only the shared registry in *directory*, with no path discovery."""
    path = directory / RECORD_NAME
    try:
        records = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ServiceRecordUnreadable(f"无法读取服务记录 {path}：{exc}") from exc
    if (not isinstance(records, dict)
            or any(not name or name in (".", "..") or Path(name).name != name or "\x00" in name
                   or not isinstance(entry, dict) for name, entry in records.items())):
        raise ServiceRecordUnreadable(f"服务记录 {path} 的格式无法识别")
    return records


def registered_database_names(directory: Path) -> set[str]:
    """Find names already used for this directory's registry or a service lock."""
    return set(read_directory_records(directory)) | {
        lock.name.removesuffix(_LOCK_SUFFIX) for lock in directory.glob(f"*{_LOCK_SUFFIX}")
    }


def _validate_addresses(database: Path, entry: dict | None) -> None:
    if entry is None:
        return
    try:
        if "url" in entry:
            _, port = loopback_address(entry["url"])
            if "port" in entry and (type(entry["port"]) is not int or entry["port"] != port):
                raise ValueError("address and port disagree")
        elif entry.get("port") is not None:
            raise ValueError("port without address")
        if "configured_url" in entry:
            loopback_address(entry["configured_url"])
    except (AttributeError, TypeError, ValueError) as exc:
        raise ServiceRecordUnreadable(f"服务记录里数据库 {database} 的地址无法识别") from exc


def read_service_record(database: Path) -> dict | None:
    """Read one database's entry; an unreadable record has unknown history."""
    from aiteam.database_path import resolve_database

    real = resolve_database(database)
    entry = read_directory_records(real.parent).get(real.name)
    _validate_addresses(real, entry)
    return entry


def update_service_record(database: Path, change: Callable[[dict | None], dict | None]) -> dict | None:
    """Read/modify/write one database's entry atomically, returning its previous value."""
    from aiteam.database_path import resolve_database

    real = resolve_database(database)
    path = real.parent / RECORD_NAME
    with lock_file(path.with_name(_RECORD_LOCK), patience=5.0) as fd:
        if fd is None:
            raise TimeoutError(f"服务记录 {path} 一直被别的进程改写")
        records = read_directory_records(path.parent)
        previous = records.get(real.name)
        _validate_addresses(real, previous)
        updated = change(previous.copy() if previous is not None else None)
        _validate_addresses(real, updated)
        if updated == previous:
            return previous
        if updated is None:
            records.pop(real.name)
        else:
            records[real.name] = updated
        write_text_atomically(path, json.dumps(records, ensure_ascii=False, indent=2) + "\n", fsync=True)
        return previous


def published_address(database: Path) -> str | None:
    """The address a service last published, or None if none ever did."""
    return (read_service_record(database) or {}).get("url")


def publish_address(database: Path, url: str) -> None:
    """Record that *database*'s service answers at *url*, with this process as the
    publisher. Called by the service lock's holder; keeps every other field and every
    other database's entry."""
    _, port = loopback_address(url)
    update_service_record(database, lambda previous: {**(previous or {}), "url": url, "port": port,
                                                       "pid": os.getpid()})
