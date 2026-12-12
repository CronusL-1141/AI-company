"""E39: introduce agent session launching once per host."""

from __future__ import annotations

from sys import platform

from aiteam.api.session_launch import settings
from aiteam.services.notices.detectors import (
    DEFAULT_TIMEOUT_S,
    DetectContext,
    Finding,
    Scope,
    pending_host_introduction,
)

CATALOG_ID = "session_launch_intro"


def available() -> bool:
    """Whether an agent can open a session window from this installation."""
    return platform == "darwin" and settings.agent_enabled() and settings.unavailable_reason() is None


class SessionLaunchIntroDetector:
    name = CATALOG_ID
    catalog_ids = (CATALOG_ID,)
    timing = frozenset({"session_start"})
    hosts = frozenset({"cc", "codex"})
    timeout_s = DEFAULT_TIMEOUT_S

    def applies(self, ctx: DetectContext) -> bool:
        return True

    def scope(self, ctx: DetectContext) -> Scope:
        return Scope(keys=(f"{CATALOG_ID}:{ctx.host}",))

    async def detect(self, ctx: DetectContext) -> list[Finding]:
        if not available():
            return []
        return await pending_host_introduction(ctx, CATALOG_ID)
