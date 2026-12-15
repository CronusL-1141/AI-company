"""Every write or delete the OS makes inside a folder it manages goes through here.

Managed folders: a Claude Code config folder, a Codex home, a project folder. The
one rule: the managed root itself may be a link (the user keeps the whole folder
elsewhere; it is resolved once and used as it is), and each level below it down to
the target (every folder in between, the target) is looked at with lstat. A link at
any of those levels means the user arranged that place themselves (a dotfiles
checkout, a shared folder): the OS writes nothing there, deletes nothing, backs
nothing up, and the caller names the path and the link in its preview or output.
Levels that do not exist yet are fine: they are created as plain folders
(maintainer ruling 2026-11-29, task 0daeae48).

:func:`chain_identity` (the root, as a link and resolved, and every existing level
below it) is what confirmation tokens and caches built over such paths must
include: moving a folder away and linking it back keeps every file's bytes, size
and modification time, and only the identity of the levels shows the change.

A directory junction is a link here too: on Windows it is how a folder is usually
put elsewhere (no privilege needed), and lstat reports it as a plain folder.

Windows refuses to replace a file another process has open (the entry stub reading
``CURRENT``, a virus scanner) and a read-only one; a replace there clears the target's
read-only bit and retries for up to ``REPLACE_WAIT`` seconds while the target is held
(docs/atomic-install-design.md L17).

Known limits, accepted as residual risk: a link swapped in between the last check
and the rename is not caught (the window is the write itself); the generator that
writes the repo's own plugin/agents is outside the rule.

Lives in the hook folder and ships inside every hook version folder
(docs/atomic-install-design.md D8): the plugin's self-heal runs before the package is
installed and the main chain removal after the plugin is gone, so both load it from
beside themselves, as the installers and the Codex adapter do by path. Package code
imports ``aiteam.services.managed_paths``, which is this module. Standard library only.
"""

from __future__ import annotations

import errno
import os
import secrets
import shutil
import stat
import time
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from pathlib import Path

WINDOWS = os.name == "nt"
# IO_REPARSE_TAG_MOUNT_POINT: what os.lstat reports in st_reparse_tag for a directory junction (Windows).
_JUNCTION_TAG = 0xA0000003
# How long a Windows replace waits for a target another process holds open.
REPLACE_WAIT = 5.0


class LinkedPathError(OSError):
    """``target`` is at or under a link (``link``): the user's arrangement, never written or deleted."""

    def __init__(self, target: Path, link: Path) -> None:
        super().__init__(f"{target} is at or under the link {link} (the user's own arrangement); "
                         "nothing is written or deleted there")
        self.target = target
        self.link = link


def _levels(root: Path, target: Path) -> list[Path]:
    """``root`` and every path from it down to ``target``; ValueError when ``target`` is outside ``root``."""
    levels = [root]
    for part in target.relative_to(root).parts:
        levels.append(levels[-1] / part)
    return levels


def _is_link(info: os.stat_result) -> bool:
    """Whether an lstat result is a link: a symbolic link, or a directory junction (Windows)."""
    return stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) == _JUNCTION_TAG


def _metadata(anchor: Path, target: Path, *, member: bool) -> tuple[os.stat_result, str | None] | None:
    if ".." in target.relative_to(anchor).parts:
        raise ValueError("An archive path must stay inside its root")
    levels = _levels(anchor, target)
    try:
        if len(levels) == 1:
            return anchor.stat(), None
        for level in levels[1:]:
            info = os.lstat(level)
            if member and level == target and stat.S_ISLNK(info.st_mode):
                return info, os.readlink(level)
            if _is_link(info) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise LinkedPathError(target, level)
    except FileNotFoundError:
        return None
    return info, None


def metadata(anchor: Path, target: Path) -> os.stat_result | None:
    """Read metadata without opening file contents. Reject links and reparse points below the chosen root."""
    result = _metadata(anchor, target, member=False)
    return result[0] if result else None


def member_metadata(anchor: Path, target: Path) -> tuple[os.stat_result, str | None] | None:
    """Inspect an archive member, returning the literal name of a leaf symlink without following it."""
    return _metadata(anchor, target, member=True)


def find_link(root: Path, target: Path) -> Path | None:
    """The first level below ``root`` down to ``target`` (inclusive) that is a link, or None.

    The root itself is not looked at: a managed root that is a link is the user's
    choice of where the whole folder lives, and is used through the link.
    """
    for level in _levels(root, target)[1:]:
        try:
            if _is_link(os.lstat(level)):
                return level
        except (FileNotFoundError, NotADirectoryError):
            return None  # nothing below a missing level exists, so nothing below is a link
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return level  # a loop on the way: named like any link, never an error
            raise
    return None


def is_app_execution_alias(path: Path) -> bool:
    """Read the Windows Store alias tag without opening or resolving the application."""
    return getattr(path.lstat(), "st_reparse_tag", 0) == getattr(stat, "IO_REPARSE_TAG_APPEXECLINK", 0x8000001B)


def link_target(link: Path) -> str:
    """What ``link`` points to, as the user wrote it (relative or not); "?" when it cannot be read."""
    try:
        return os.readlink(link)
    except OSError:
        return "?"


def describe_link(link: Path) -> str:
    """``<link> -> <where it points>``: how the installers, the diagnosis and the Codex adapter name a link."""
    return f"{link} -> {link_target(link)}"


@dataclass(frozen=True)
class Seen:
    """What one managed path is right now (:func:`inspect`); never followed through a link."""

    kind: str                 # "linked" | "absent" | "other" | "unknown" | "file"
    link: Path | None = None  # for "linked": the level that is a link
    data: bytes = b""         # for "file": its bytes
    present: bool = True      # something is at the path ("linked": seen through the link, never read)


def _read(target: Path, limit: int | None) -> bytes | None:
    """``target``'s bytes (following any link), None when they cannot be read or exceed ``limit``."""
    try:
        with open(target, "rb") as stream:
            data = stream.read() if limit is None else stream.read(limit + 1)
    except OSError:
        return None
    return None if limit is not None and len(data) > limit else data


def inspect(root: Path, target: Path, *, limit: int | None = None, follow: bool = False) -> Seen:
    """The state of ``target`` below ``root``, by the one link rule; never raises for what is on disk.

    "linked": a level from below ``root`` down to ``target`` is a link (dangling, a loop,
    or a link to an empty folder alike; ``target`` there or not). "absent": no link on
    the way, nothing there, and every level above it a folder or not there yet (so it
    can be written). "other": there, not a regular file. "unknown": cannot be
    determined: any read error, larger than ``limit``, or a level above it that is not
    a folder (nothing can be there, nothing can be written there). "file": its bytes in
    ``data``. Only a ``target`` outside ``root`` raises (ValueError: the caller's bug).

    The general rule (design §10.4 B): a read may follow a link, a write or delete never
    does. ``follow`` reads a target at or under a link through it: "linked" with its bytes
    in ``data`` (``present`` False when nothing is there), or "other" / "unknown" when it
    is not a file / cannot be read. ``link`` stays set either way: a write decision
    refuses any ``Seen`` with a ``link``.
    """
    _levels(root, target)
    try:
        link = find_link(root, target)
        if link is not None:
            if not follow:
                return Seen("linked", link, present=os.path.lexists(target))
            if not os.path.exists(target):
                return Seen("linked", link, present=False)  # dangling or a loop: nothing to read
            if not os.path.isfile(target):
                return Seen("other", link)
            data = _read(target, limit)
            return Seen("unknown", link) if data is None else Seen("linked", link, data=data)
        info = os.lstat(target)
    except FileNotFoundError:
        return Seen("absent", present=False)
    except NotADirectoryError:
        return Seen("unknown", present=False)
    except OSError:
        return Seen("unknown")
    if not stat.S_ISREG(info.st_mode):
        return Seen("other")
    data = _read(target, limit)
    return Seen("unknown") if data is None else Seen("file", data=data)


def signature(root: Path, target: Path) -> tuple:
    """A cache key for ``target`` below ``root`` by the same link rule as :func:`inspect`; never raises.

    ("linked", link) | ("absent",) | ("unknown",) | ("present", mode, mtime, ctime, size, inode):
    what a cache over one installed file must change with, without reading it.
    """
    _levels(root, target)
    try:
        link = find_link(root, target)
        if link is not None:
            return ("linked", str(link))
        info = os.lstat(target)
    except (FileNotFoundError, NotADirectoryError):
        return ("absent",)
    except OSError:
        return ("unknown",)
    return "present", info.st_mode, info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_ino


def copy_state(seen: Seen, *, owned: Collection[str], current: str | None,
               digest: Callable[[bytes], str]) -> str:
    """One file against an ownership rule: linked | missing | unknown | users | current | stale.

    ``owned``: the digests that are the OS's own bytes for this name (every version a
    ledger lists, or the one a receipt recorded); ``current``: the digest it ships now,
    None for a retired name; ``digest``: how bytes are hashed under this rule. Bytes
    outside ``owned`` are the user's even when they equal ``current``.
    """
    if seen.kind in ("linked", "unknown"):
        return seen.kind
    if seen.kind == "absent":
        return "missing"
    actual = digest(seen.data) if seen.kind == "file" else None
    if actual not in owned:
        return "users"
    return "current" if actual == current else "stale"


def group_links(paths: Iterable[tuple[Path, Path]]) -> dict[Path, list[Path]]:
    """{link: the paths at or under it} for (path, link) pairs, so a folder link is named once."""
    groups: dict[Path, list[Path]] = {}
    for path, link in paths:
        groups.setdefault(link, []).append(path)
    return groups


def physical_root(root: Path) -> tuple[str, int, int] | None:
    """(realpath, device, inode) of the folder ``root`` resolves to; None when it does not resolve."""
    try:
        info = os.stat(root)
    except OSError:
        return None
    return os.path.realpath(root), info.st_dev, info.st_ino


def chain_identity(root: Path, target: Path) -> tuple:
    """The physical root, then (mode, inode) of every existing level from the root down to ``target``.

    The physical root (realpath, device, inode) changes when a root link is pointed
    elsewhere, even at a byte-equal copy. The walk stops at a link below the root:
    what lies beyond it is the user's and is never followed (a loop included).
    """
    physical = physical_root(root)
    if physical is None:
        return ()
    identity: list[tuple] = [physical]
    for depth, level in enumerate(_levels(root, target)):
        try:
            info = os.lstat(level)
        except OSError:  # missing, not a folder, or a loop through the root: nothing further to tell
            break
        identity.append((info.st_mode, info.st_ino))
        if depth and _is_link(info):
            break
    return tuple(identity)


def check(root: Path, target: Path) -> None:
    """Raise LinkedPathError unless the OS may write or delete ``target`` under ``root``."""
    link = find_link(root, target)
    if link is not None:
        raise LinkedPathError(target, link)


def make_root(root: Path) -> None:
    """Create the managed folder itself when nothing is there (a fresh install); a link to it is used as it is."""
    if not os.path.lexists(root):
        root.mkdir(parents=True, exist_ok=True)


def make_dir(root: Path, folder: Path, *, mode: int | None = None) -> None:
    """Create ``folder`` under ``root`` as a plain folder (with the folders above it); one already there is kept.

    ``mode`` is the new folder's permissions (under the umask, as ``mkdir`` gives them),
    e.g. 0o700 for a runtime folder; the folders above it get the default. A link on
    the way raises LinkedPathError, something other than a folder there NotADirectoryError.
    """
    check(root, folder)
    _make_parents(root, folder)
    if not os.path.lexists(folder):
        try:
            os.mkdir(folder, 0o777 if mode is None else mode)
        except FileExistsError:
            pass  # made meanwhile; judged below like one that was there
    check(root, folder)
    if not os.path.isdir(folder):
        raise NotADirectoryError(f"{folder} is not a folder")


def open_append(root: Path, target: Path, *, binary: bool = False, mode: int = 0o666):
    """Open ``target`` under ``root`` for appending (a lock file, a log), creating it; never through a link.

    A file appended to cannot be replaced atomically, so it is opened in place: checked
    first like every write, and opened with O_NOFOLLOW where the platform has it, so a
    link swapped in as the target itself is refused by the open too.
    """
    check(root, target)
    _make_parents(root, target)
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    return os.fdopen(os.open(target, flags, mode), "ab" if binary else "a", **({} if binary else {"encoding": "utf-8"}))


def _make_parents(root: Path, target: Path) -> None:
    """Create a missing root, then the missing folders down to ``target`` as plain folders, checking each."""
    make_root(root)
    for level in _levels(root, target)[1:-1]:
        check(root, level)
        if not os.path.lexists(level):
            level.mkdir(exist_ok=True)


def _writable(mode: int | None) -> int | None:
    """The temporary file's permissions: the final ones plus the owner's write bit (the content must go in)."""
    return None if mode is None else mode | stat.S_IWUSR


def _temporary(target: Path, mode: int | None) -> str:
    """A new empty file next to ``target`` that is never wider than its final permissions.

    With ``mode`` the file is created with ``_writable(mode)`` and set to exactly that
    before any content is written: ``fchmod`` where it exists, ``os.chmod`` otherwise
    (Windows before Python 3.13, where only the read-only bit exists anyway). So a
    0600 file never exists as a wider one even briefly. Without ``mode``: 0o666 under
    the umask, as a plain open() would.
    """
    writable = _writable(mode)
    for _attempt in range(16):
        candidate = target.with_name(f".{target.name}.{secrets.token_hex(6)}")
        try:
            handle = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666 if writable is None else writable)
        except FileExistsError:
            continue
        try:
            if writable is not None:  # the umask may have taken bits the target needs
                if hasattr(os, "fchmod"):
                    os.fchmod(handle, writable)
                else:
                    os.chmod(candidate, writable)
        finally:
            os.close(handle)
        return str(candidate)
    raise FileExistsError(f"no free temporary name next to {target}")


def _move_into_place(temporary: str, target: Path) -> None:
    """``os.replace``; on Windows first clear the target's read-only bit, and retry while another process holds it.

    POSIX replaces whatever the target's mode and whoever has it open. Windows refuses
    both (PermissionError): the read-only bit is cleared (the file is replaced anyway,
    and the new one carries its own mode), and a target held open is retried with
    growing pauses for up to ``REPLACE_WAIT`` seconds before the error is raised.
    """
    deadline = time.monotonic() + REPLACE_WAIT
    pause = 0.01
    while True:
        try:
            if WINDOWS:
                _clear_read_only(target)
            os.replace(temporary, target)
            return
        except PermissionError:
            if not WINDOWS or time.monotonic() + pause > deadline:
                raise
            time.sleep(pause)
            pause = min(pause * 2, 0.5)


def _clear_read_only(target: Path) -> None:
    """Give an existing ``target`` its write bit back (the one mode bit Windows keeps)."""
    try:
        mode = os.lstat(target).st_mode
    except FileNotFoundError:
        return
    if not mode & stat.S_IWRITE:
        os.chmod(target, stat.S_IMODE(mode) | stat.S_IWRITE)


def _discard(temporary: str) -> None:
    """Remove a temporary file left by a failed write; Windows will not delete a read-only one."""
    try:
        os.unlink(temporary)
    except FileNotFoundError:
        pass
    except PermissionError:
        if not WINDOWS:
            raise
        os.chmod(temporary, stat.S_IWRITE)
        os.unlink(temporary)


def _replace(root: Path, target: Path, fill: Callable[[str], None], mode: int | None) -> None:
    """Write a temporary file next to ``target`` with ``fill`` and move it into place, checked twice."""
    check(root, target)
    _make_parents(root, target)
    temporary = _temporary(target, mode)
    try:
        fill(temporary)
        if mode is not None and mode != _writable(mode):
            os.chmod(temporary, mode)  # a read-only target: drop the owner's write bit, never widening
        check(root, target)  # again right before the rename: a link may have appeared meanwhile
        _move_into_place(temporary, target)
    finally:
        _discard(temporary)


def write_bytes(root: Path, target: Path, content: bytes, *, mode: int | None = None) -> None:
    """Atomically write ``content`` to ``target`` under ``root``.

    Without ``mode`` a file that exists keeps its permissions and a new one gets the
    umask default, as an in-place write would.
    """
    if mode is None and target.is_file():
        mode = stat.S_IMODE(target.stat().st_mode)

    def fill(temporary: str) -> None:
        with open(temporary, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())

    _replace(root, target, fill, mode)


def copy_file(root: Path, source: Path, target: Path) -> None:
    """Atomically copy ``source`` (content, mode and times) to ``target`` under ``root``."""
    _replace(root, target, lambda temporary: shutil.copy2(source, temporary), stat.S_IMODE(source.stat().st_mode))


def backup(root: Path, target: Path, suffix: str) -> Path | None:
    """Copy an existing ``target`` to ``<target><suffix>`` next to it; None when there is nothing to keep."""
    check(root, target)
    if not target.is_file():
        return None
    copy = target.with_name(target.name + suffix)
    copy_file(root, target, copy)
    return copy


def unlink(root: Path, target: Path, *, missing_ok: bool = False) -> None:
    """Delete ``target`` under ``root``."""
    check(root, target)
    target.unlink(missing_ok=missing_ok)


def remove_empty_dir(root: Path, folder: Path) -> bool:
    """Remove ``folder`` under ``root`` when it is a plain, empty folder; True when removed."""
    if find_link(root, folder) is not None:
        return False
    try:
        folder.rmdir()
    except OSError:
        return False
    return True
