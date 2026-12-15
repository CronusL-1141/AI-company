"""Resolve and run a host CLI using arguments in the user's terminal."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from aiteam import executables
from aiteam.session_env import scrub_session_env
from aiteam.types import SessionLaunch

from .host_lookup import absolute_path_entries, find_posix_host
from .host_lookup import codex_home as _codex_home
from .launch_script import host_arguments, host_environment

_WINDOWS = sys.platform == "win32"
_NO_DAEMON = re.compile(rb"(^|[\s,])--no-daemon([\s,=]|$)")


class UnsupportedHostWrapperError(ValueError):
    """The host entry found on Windows would need a shell."""


def _windows_host(row: SessionLaunch, name: str) -> Path | None:
    # An explicit search avoids Windows inserting the caller's current directory.
    # Only executable files go to CreateProcess with the first message attached.
    path_entries = absolute_path_entries()
    for directory in path_entries:
        candidate = directory / f"{name}.exe"
        if executables.is_executable(candidate):
            return candidate

    if row.host == "codex":
        configured = executables.configured(executables.CODEX_ENV)
        if configured is not None:
            if configured.suffix.lower() != ".exe":
                raise UnsupportedHostWrapperError
            return configured
        standalone = _codex_home(row) / executables.CODEX_STANDALONE_BIN / f"{name}.exe"
        if executables.is_executable(standalone):
            return standalone

    extras = [path for directory in executables.PATH_EXTRA_DIRS
              if (path := Path(directory).expanduser()).is_absolute()]
    for directory in extras:
        candidate = directory / f"{name}.exe"
        if executables.is_executable(candidate):
            return candidate
    if any((directory / f"{name}{suffix}").is_file()
           for directory in [*path_entries, *extras] for suffix in (".cmd", ".bat", ".ps1")):
        raise UnsupportedHostWrapperError
    return None


def find_host(row: SessionLaunch) -> Path | None:
    name = "codex" if row.host == "codex" else "claude"
    if _WINDOWS:
        return _windows_host(row, name)
    return find_posix_host(row)


def _supports_no_daemon(program: Path, cwd: str, env: dict[str, str]) -> bool:
    try:
        help_result = subprocess.run(
            [program, "--help"], cwd=cwd, env=env, timeout=10, check=False,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return bool(_NO_DAEMON.search(help_result.stdout))


def execute_host(program: Path, row: SessionLaunch, prompt: str) -> int:
    env = scrub_session_env()
    if sys.flags.isolated and env.get("AITEAM_DESKTOP_VERSION_DIR"):
        # The native launcher clears inherited Python settings before injecting
        # its own. Drop the bundled runtime's settings at the host boundary.
        for key in tuple(env):
            if key.upper().startswith("PYTHON"):
                del env[key]
    for key in ("AITEAM_LAUNCH_ID", "AITEAM_BUILD_ID", "AITEAM_DESKTOP_VERSION_DIR",
                "AITEAM_DESKTOP_ROOT", "AITEAM_RUNTIME_MANAGER"):
        env.pop(key, None)
    env.update(host_environment(row))
    mode = "legacy" if row.host == "codex" and _supports_no_daemon(program, row.cwd, env) else "tui"
    result = subprocess.run(
        [program, *host_arguments(row, mode), prompt],
        cwd=row.cwd, env=env, check=False,
    )
    return result.returncode
