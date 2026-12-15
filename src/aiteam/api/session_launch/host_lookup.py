"""Find interactive host executables for the terminal launch backends."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from aiteam import executables, paths
from aiteam.types import SessionLaunch


def absolute_path_entries() -> list[Path]:
    entries = map(Path, os.get_exec_path())
    return [entry for entry in entries if entry.is_absolute()]


def codex_home(row: SessionLaunch) -> Path:
    # The fallback lookup uses the selected or default account, independent of
    # the account that started the API.
    return Path(row.account_dir or paths.CODEX_DEFAULT_HOME).expanduser()


def find_posix_host(row: SessionLaunch) -> Path | None:
    """The user's interactive Codex on PATH takes precedence over bundled copies."""
    if row.host != "codex":
        return executables.find("claude")
    search = os.pathsep.join(map(str, absolute_path_entries()))
    preferred = shutil.which("codex", path=search)
    if preferred is not None:
        return Path(preferred)
    return executables.find_codex(codex_home(row))
