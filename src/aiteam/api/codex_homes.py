"""Compare storage locations only after a local Codex writer is verified."""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

from aiteam.hooks import managed_paths
from aiteam.paths import configured_codex_sqlite_home

log = logging.getLogger(__name__)
_MAX_CONFIG_BYTES = 1024 * 1024


def _directory_identity(path: Path) -> tuple[int, int] | None:
    if not path.is_absolute():
        return None
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        log.debug("Could not identify Codex storage directory")
        return None
    if stat.S_ISDIR(info.st_mode) and info.st_ino:
        return info.st_dev, info.st_ino
    return None


def same_directory(left: Path, right: Path) -> bool:
    """Compare existing absolute directories by device and inode, including aliases."""
    identity = _directory_identity(left)
    return identity is not None and identity == _directory_identity(right)


def checked_stat(root: Path, path: Path) -> os.stat_result:
    """Allow a linked storage root, but no links below it."""
    managed_paths.check(root, path)
    info = path.stat()
    managed_paths.check(root, path)
    return info


def owned_file(directory: Path, observed: Path) -> os.stat_result | None:
    """Match a direct child of a possibly linked root to a same-user physical file.

    The caller supplies the expected basename. Reject a file-level link
    even when it points back at the observed inode.
    """
    if not same_directory(directory, observed.parent):
        return None
    expected = directory / observed.name
    try:
        info = checked_stat(directory, expected)
        if (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                and os.path.samestat(info, checked_stat(observed.parent, observed))):
            return info
    except FileNotFoundError:
        pass
    return None


def sqlite_directory(home: Path, override: Path | None = None) -> Path:
    """Resolve a writer's own config, environment override, then its home."""
    config = managed_paths.inspect(home, home / "config.toml", limit=_MAX_CONFIG_BYTES, follow=True)
    if config.kind == "absent":
        return override or home
    if config.kind not in {"file", "linked"} or not config.present:
        raise ValueError("Cannot verify Codex SQLite configuration")
    # The API's HOME and CODEX_SQLITE_HOME can belong to another account.
    return configured_codex_sqlite_home(home, config.data, expand_user=False) or override or home


def same_storage(home: Path, other: Path, *, sqlite_home: Path | None = None) -> bool:
    """Compare a verified writer and another home on a worker thread.

    Only the writer can supply an observed SQLite override. The caller checks
    that the current writer and its directories remain usable before delivery.
    """
    if not home.is_absolute() or not other.is_absolute():
        return False
    if home == other:
        return True
    writer = _directory_identity(home)
    reported = _directory_identity(other)
    if writer is None or reported is None:
        return False
    if writer == reported or same_directory(home / "sessions", other / "sessions"):
        return True
    try:
        writer_sqlite = sqlite_directory(home, sqlite_home)
        reported_sqlite = sqlite_directory(other)
    except (OSError, ValueError, RecursionError):
        log.debug("Could not resolve Codex SQLite storage from local paths")
        return False
    return same_directory(writer_sqlite, reported_sqlite)
