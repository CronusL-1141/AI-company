"""What one Codex observer release is: its files and its version, one rule for the adapter, E13 and I28.

docs/atomic-install-design.md §3.6: the adapter writes one observer version folder
(``hook_versions.Release``) of the surface's entries, their companion modules and the
two modules both harnesses share; the folder is named by ``project.version`` in the
tree's ``pyproject.toml``. The adapter (scripts/codex_adapter.py) installs it, E13
(services/notices/detectors/codex_copies.py) and I28 (scripts/check_codex_installed_hooks.py)
compare an install with it; each reads the surface its own way (E13 never executes the
tree it compares against), and all three take the file set and the version from here.

Standard library only: the adapter loads it by path from its own tree.
"""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Iterable
from pathlib import PurePath, PurePosixPath, PureWindowsPath

# The modules both harnesses have shared since the first observer release: every version
# folder carries them beside the entries that load them. Never add to these. A released
# adapter reads this list out of the program that runs it, a newer one when an update is
# undone, and then looks for each name in its own files. A module shared since then is one
# of its tree's CODEX_SUPPORT_MODULES (plugin/harness/codex/surface.py).
SHARED_MODULES = ("hook_core.py", "user_notice.py")
PROJECT = "pyproject.toml"


def hook_files(entries: Iterable[str], companions: Iterable[str]) -> tuple[str, ...]:
    """Every file of one observer version folder, in order: the entries, their companions, the shared modules."""
    return tuple(dict.fromkeys((*entries, *companions, *SHARED_MODULES)))


def project_version(text: str) -> str:
    """``project.version`` of a pyproject.toml's text; "" when it names none.

    Raises ``tomllib.TOMLDecodeError`` (a ValueError) for text that is not TOML: each
    caller decides what an unreadable file means to it.
    """
    project = tomllib.loads(text).get("project", {})
    version = project.get("version", "") if isinstance(project, dict) else ""
    return version if isinstance(version, str) else ""



def handler_command_key(handler: dict, *, windows: bool | None = None) -> str:
    """The command field Codex selects on this platform."""
    if windows is None:
        windows = os.name == "nt"
    if windows:
        for key in ("commandWindows", "command_windows"):
            if key in handler:
                return key
    return "command"


def handler_command(handler: dict, *, windows: bool | None = None) -> object:
    return handler.get(handler_command_key(handler, windows=windows))


def hook_operand(args: list[str], *, windows: bool | None = None) -> PurePath | None:
    """Recognize a direct script, interpreter operand, or Codex desktop launcher operand."""
    if windows is None:
        windows = os.name == "nt"
    path_type = PureWindowsPath if windows else PurePosixPath
    if not args:
        return None
    executable = path_type(args[0])
    executable_name = executable.name.lower()
    if executable_name in {"aiteam-host", "aiteam-host.exe"}:
        if not executable.is_absolute() or args[1:3] != ["hook", "codex"] or len(args) < 4:
            return None
        script = path_type(args[3])
    elif len(args) >= 2 and re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)*)?(?:\.exe)?", executable_name):
        script = path_type(args[1])
    else:
        script = executable
    return script if script.suffix.lower() in {".py", ".sh"} else None
