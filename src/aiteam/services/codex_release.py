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

import tomllib
from collections.abc import Iterable

# The modules both harnesses share (scripts/check_codex_isolation.py VERBATIM_COPIES):
# every observer version folder carries them beside the entries that load them.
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
