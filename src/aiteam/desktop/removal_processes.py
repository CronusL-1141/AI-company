"""Read-only usage checks for explicit cleanup of the installed desktop program."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path

import psutil

from aiteam.runtime.lsof import split_mount_warnings


def _process_paths(process: psutil.Process) -> Iterator[str]:
    readers = (
        process.exe,
        process.cwd,
        lambda: (item.path for item in process.open_files()),
    )
    if callable(maps := getattr(process, "memory_maps", None)):
        readers += (lambda: (item.path for item in maps()),)
    for read in readers:
        try:
            value = read()
            if isinstance(value, str):
                yield value
            else:
                yield from value
        except psutil.NoSuchProcess:
            return
        except (psutil.AccessDenied, OSError):
            # System and other users' processes can be opaque to an unprivileged user.
            continue


def _mac_file_use(versions: Path | None, entries: tuple[Path, ...]) -> bool | None:
    # On macOS psutil lacks memory_maps. lsof also covers a foreign interpreter
    # loading a native module from the bundled version.
    arguments = ["/usr/sbin/lsof", "-nP", "-Fp"]
    if versions is not None:
        arguments.extend(("+D", str(versions)))
    if entries:
        arguments.extend(("--", *(str(entry) for entry in entries)))
    try:
        result = subprocess.run(
            arguments, stdin=subprocess.DEVNULL, capture_output=True,
            check=False, timeout=15, env={"LC_ALL": "C", "PATH": os.defpath, "HOME": str(Path.home())},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if any(line.startswith(b"p") and line[1:].isdigit() for line in result.stdout.splitlines()):
        return True
    mounts, complaint = split_mount_warnings(os.fsdecode(result.stderr))
    checked = [*entries, *([versions] if versions is not None else [])]
    if (result.returncode in (0, 1) and not complaint and not result.stdout.strip()
            and all(_holds_none_of(mount, checked) for mount in mounts)):
        return False
    return None


def _holds_none_of(mount: str, checked: Iterable[Path]) -> bool:
    """Whether nothing ``checked`` is on, or has under it, a file system lsof could not stat.

    False for a name lsof did not print as it is: it escapes some characters with a
    backslash or a caret. The mount itself is not touched, a dead one would block; the
    system lists it by its real path.
    """
    if not mount.startswith("/") or not mount.isascii() or "\\" in mount or "^" in mount:
        return False
    resolved = [Path(os.path.realpath(path)) for path in checked]
    return not any(path.is_relative_to(mount) or Path(mount).is_relative_to(path) for path in resolved)


def program_in_use(versions: Path | None, entries: tuple[Path, ...]) -> bool | None:
    """True for a holder, False for a clear scan, None if the probe failed."""
    if versions is None and not entries:
        return False

    def matches(raw: str) -> bool:
        path = Path(raw.removesuffix(" (deleted)"))
        if not path.is_absolute():
            return False
        path = Path(os.path.normpath(path))
        return path in entries or (versions is not None and path.is_relative_to(versions))

    if matches(sys.executable):
        return True
    try:
        for process in psutil.process_iter():
            if any(matches(path) for path in _process_paths(process)):
                return True
    except (psutil.Error, OSError):
        return None
    if sys.platform == "darwin":
        return _mac_file_use(versions, entries)
    return False


def first_windows_delete_blocker(files: Iterable[Path]) -> Path | None:
    """Check Windows delete sharing before removing any member of a release."""
    if os.name != "nt":
        return None

    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                          wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    open_file.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL

    delete_access = 0x00010000
    share_read_write_delete = 0x7
    open_existing = 3
    open_reparse_point = 0x00200000
    invalid_handle = ctypes.c_void_p(-1).value
    for path in files:
        name = str(path)
        if name.startswith("\\\\") and not name.startswith("\\\\?\\"):
            name = "\\\\?\\UNC\\" + name[2:]
        elif not name.startswith("\\\\?\\"):
            name = "\\\\?\\" + name
        handle = open_file(name, delete_access, share_read_write_delete, None,
                           open_existing, open_reparse_point, None)
        if handle == invalid_handle:
            if ctypes.get_last_error() not in (2, 3):  # The file or its parent disappeared.
                return path
        elif not close(handle):
            return path
    return None
