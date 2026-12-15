"""Identify a Codex installation and the spelling of the service's configured home.

Two questions the resolved path cannot answer: whether a home is configured at all
(native Codex keeps the default home as spelled and canonicalizes a configured one)
and the spelling a recorded path may still carry (alias comparisons).
"""

from __future__ import annotations

import os
from pathlib import Path

from aiteam import paths
from aiteam.hooks import managed_paths
from aiteam.services.codex_orca import Mirrors
from aiteam.types import CodexInstallation


def resolve_installation(home: Path | None = None) -> CodexInstallation | None:
    """Resolve one installation in an IO worker. Only an explicit local check omits the home."""
    try:
        default = Path(paths.CODEX_DEFAULT_HOME).expanduser().absolute()
        if home is None:
            home = paths.codex_home().absolute()
        if not home.is_absolute() or ".." in home.parts or not home.is_dir():
            return None
        source = Mirrors(managed_paths).inspection_source(home, default)
        if source is None:
            return None
        # Classify the reported path before canonicalizing aliases to a shared installation.
        actual = home if home == default else home.resolve(strict=True)
        return CodexInstallation(actual, actual if source == home else source)
    except (OSError, RuntimeError, ValueError):
        return None


def configured_codex_home() -> str | None:
    """CODEX_HOME as configured, trimmed and not expanded; None when unset or blank (as in aiteam.paths)."""
    return os.environ.get("CODEX_HOME", "").strip() or None
