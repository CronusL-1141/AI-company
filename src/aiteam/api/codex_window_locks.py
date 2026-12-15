"""Read Codex writer locks and terminal descriptors through the native process APIs."""

from __future__ import annotations

import ctypes
import errno
import os
import re
import stat
import struct
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from aiteam.api import codex_homes
from aiteam.services import managed_paths

WRITER_LOCK_DIR = "thread-writer-locks"
_TTY_DEVICE = re.compile(r"/dev/(?:pts/[0-9]+|tty[0-9A-Za-z]*|console|hvc[0-9]+)")
_THREAD_LOCK_NAME = re.compile(r"([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})\.lock")


@dataclass(frozen=True)
class WriterLock:
    fd: int
    path: Path
    thread_id: str
    device: int
    inode: int

    def same_file(self, info: os.stat_result) -> bool:
        return stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == (self.device, self.inode)

    def belongs_to(self, home: Path) -> bool:
        """A profile may share its lock directory, never an individual lock link."""
        if self.path.name != f"{self.thread_id}.lock":
            return False
        info = codex_homes.owned_file(home / WRITER_LOCK_DIR, self.path)
        return info is not None and info.st_nlink == 1 and self.same_file(info)


def matching_lock(locks: tuple[WriterLock, ...], home: Path, thread_id: str, *,
                  exclusive: bool = False) -> WriterLock | None:
    """A single matching writer is required. First-turn writes need the whole process."""
    if exclusive and len(locks) != 1:
        return None
    matches = [lock for lock in locks if lock.thread_id == thread_id]
    return matches[0] if len(matches) == 1 and matches[0].belongs_to(home) else None


def _writer_lock(fd: int, path: Path, device: int, inode: int) -> WriterLock | None:
    if path.parent.name != WRITER_LOCK_DIR:
        return None
    name = _THREAD_LOCK_NAME.fullmatch(path.name)
    if name is not None:
        return WriterLock(fd, path, name[1], device, inode)
    return None


def _linux_fd(pid: int, fd: int) -> WriterLock | None:
    link = Path(f"/proc/{pid}/fd/{fd}")
    path = Path(managed_paths.link_target(link))
    if path.parent.name != WRITER_LOCK_DIR or not _THREAD_LOCK_NAME.fullmatch(path.name):
        return None
    with Path(f"/proc/{pid}/fdinfo/{fd}").open(encoding="ascii") as info:
        for line in info:
            # fdinfo identifies the owner and device/inode of each live lock on this FD.
            fields = line.split()
            if fields[:1] != ["lock:"] or fields[2:6] != ["FLOCK", "ADVISORY", "WRITE", str(pid)]:
                continue
            if len(fields) != 9 or fields[7:] != ["0", "EOF"]:
                continue
            major, minor, inode = fields[6].split(":")
            lock = _writer_lock(fd, path, os.makedev(int(major, 16), int(minor, 16)), int(inode))
            managed_paths.check(path.parent, path)
            if lock is not None and lock.same_file(link.stat()) and lock.same_file(path.stat()):
                return lock
    return None


# Darwin SDK <sys/proc_info.h>. The vnode and flock structures have the same
# layouts on the two supported 64-bit Darwin architectures.
_DARWIN_LIST_FDS = 1
_DARWIN_FD_VNODE = 1
_DARWIN_FD_VNODE_PATH_INFO = 2
_DARWIN_FD = struct.Struct("=iI")
_DARWIN_OPEN_FLAGS = struct.Struct("=I")
_DARWIN_WAS_LOCKED = 0x4000  # XNU <sys/fcntl.h>: FWASLOCKED (set on successful flock).
_DARWIN_VNODE_STAT_OFFSET = 24
_DARWIN_VNODE_STAT = struct.Struct("=IHHQ")  # device, mode, nlink, inode
_DARWIN_VNODE_PATH_OFFSET = 176
_DARWIN_VNODE_PATH_SIZE = 1200
_DARWIN_FLOCK = struct.Struct("@qqihh")  # start, len, pid, type, whence


@cache
def _libproc() -> ctypes.CDLL:
    lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    lib.proc_pidinfo.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int)
    lib.proc_pidfdinfo.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int)
    return lib


def _darwin_fds(pid: int) -> Iterator[int]:
    lib = _libproc()
    ctypes.set_errno(0)
    needed = lib.proc_pidinfo(pid, _DARWIN_LIST_FDS, 0, None, 0)
    if needed <= 0:
        error = ctypes.get_errno()
        if error:
            raise OSError(error, os.strerror(error))
        return
    while True:
        buffer = ctypes.create_string_buffer(needed + 32 * _DARWIN_FD.size)
        size = lib.proc_pidinfo(pid, _DARWIN_LIST_FDS, 0, buffer, len(buffer))
        if size <= 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
        if size < len(buffer):
            break
        needed = size
    for fd, fd_type in _DARWIN_FD.iter_unpack(buffer.raw[:size]):
        if fd_type == _DARWIN_FD_VNODE:
            yield fd


def _darwin_file_has_lock(lock: WriterLock) -> bool:
    import fcntl

    # FWASLOCKED survives an explicit unlock. Query the inode for a *current*
    # whole-file exclusive flock without acquiring one. Codex retains the
    # writer FD until release and never explicitly unlocks it while open.
    fd = os.open(lock.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not lock.same_file(os.fstat(fd)):
            return False
        request = _DARWIN_FLOCK.pack(0, 0, 0, fcntl.F_WRLCK, os.SEEK_SET)
        lock_info = _DARWIN_FLOCK.unpack(fcntl.fcntl(fd, fcntl.F_GETLK, request))
        return lock_info == (0, 0, -1, fcntl.F_WRLCK, os.SEEK_SET)
    finally:
        os.close(fd)


@dataclass(frozen=True)
class _Vnode:
    path: Path
    mode: int
    device: int
    inode: int


def _darwin_vnode(pid: int, fd: int, *, writer_only: bool = False) -> _Vnode | None:
    buffer = ctypes.create_string_buffer(_DARWIN_VNODE_PATH_SIZE)
    size = _libproc().proc_pidfdinfo(pid, fd, _DARWIN_FD_VNODE_PATH_INFO, buffer, len(buffer))
    if size <= 0:
        error = ctypes.get_errno()
        if error in {errno.EBADF, errno.ENOENT, errno.ENOTSUP, errno.EINVAL}:
            return None  # Closed descriptor or a descriptor without a vnode.
        raise OSError(error, os.strerror(error))
    if size != _DARWIN_VNODE_PATH_SIZE:
        raise OSError("unexpected PROC_PIDFDVNODEPATHINFO response size")
    if writer_only and not (_DARWIN_OPEN_FLAGS.unpack_from(buffer)[0] & _DARWIN_WAS_LOCKED):
        return None
    raw_path, terminator, _ = buffer.raw[_DARWIN_VNODE_PATH_OFFSET:size].partition(b"\0")
    if not raw_path.startswith(b"/") or not terminator:
        return None
    device, mode, _, inode = _DARWIN_VNODE_STAT.unpack_from(buffer, _DARWIN_VNODE_STAT_OFFSET)
    return _Vnode(Path(os.fsdecode(raw_path)), mode, device, inode)


def _darwin_fd(pid: int, fd: int) -> WriterLock | None:
    vnode = _darwin_vnode(pid, fd, writer_only=True)
    if vnode is None or not stat.S_ISREG(vnode.mode):
        return None
    lock = _writer_lock(fd, vnode.path, vnode.device, vnode.inode)
    if lock is not None and _darwin_file_has_lock(lock):
        return lock
    return None


def _fd_is_terminal(pid: int, fd: int) -> bool:
    if sys.platform == "linux":
        link = Path(f"/proc/{pid}/fd/{fd}")
        return bool(_TTY_DEVICE.fullmatch(managed_paths.link_target(link))) and stat.S_ISCHR(link.stat().st_mode)
    vnode = _darwin_vnode(pid, fd)
    return vnode is not None and stat.S_ISCHR(vnode.mode) and bool(_TTY_DEVICE.fullmatch(os.fspath(vnode.path)))


def has_terminal_stdio(pid: int) -> bool:
    """Check both TUI descriptors. A PTY attached by an IDE may have no controlling tty."""
    try:
        return _fd_is_terminal(pid, 0) and _fd_is_terminal(pid, 1)
    except FileNotFoundError:
        return False


def _read_fd(pid: int, fd: int) -> WriterLock | None:
    try:
        if sys.platform == "linux":
            return _linux_fd(pid, fd)
        return _darwin_fd(pid, fd)
    except FileNotFoundError:
        return None


def writer_locks(pid: int) -> tuple[WriterLock, ...]:
    if sys.platform == "linux":
        with os.scandir(f"/proc/{pid}/fd") as entries:
            fds = [int(entry.name) for entry in entries]
    else:
        fds = _darwin_fds(pid)
    locks = (_read_fd(pid, fd) for fd in fds)
    return tuple(lock for lock in locks if lock is not None)


def writer_lock_still_held(pid: int, lock: WriterLock) -> bool:
    return _read_fd(pid, lock.fd) == lock


def file_descriptor_matches(pid: int, fd: int, path: Path, info: os.stat_result) -> bool:
    """Compare an open regular file's kernel identity with a previously inspected path."""
    if sys.platform == "linux":
        link = Path(f"/proc/{pid}/fd/{fd}")
        return managed_paths.link_target(link) == os.fspath(path) and os.path.samestat(link.stat(), info)
    if sys.platform == "darwin":
        vnode = _darwin_vnode(pid, fd)
        return (vnode is not None and stat.S_ISREG(vnode.mode) and vnode.path == path
                and (vnode.device, vnode.inode) == (info.st_dev, info.st_ino))
    return False
