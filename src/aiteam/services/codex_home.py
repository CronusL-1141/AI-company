"""How the service's environment gives the Codex home; where it is comes from aiteam.paths.

Two questions the resolved path cannot answer: whether a home is configured at all
(native Codex keeps the default home as spelled and canonicalizes a configured one)
and the spelling a recorded path may still carry (alias comparisons).
"""

from __future__ import annotations

import os


def configured_codex_home() -> str | None:
    """CODEX_HOME as configured, trimmed and not expanded; None when unset or blank (as in aiteam.paths)."""
    return os.environ.get("CODEX_HOME", "").strip() or None
