"""E37 wake_push_intro and E38 wake_push_degraded: the two wake push notices.

* E37, once per host: at a session start while that host's wake push runs (switch on,
  available here, a transport for it in this build). A host whose pushes do not run
  is told nothing. Once the line was delivered to that host the detector stops
  returning it, as E32 does.
* E38, once per degradation: when enough pushes written to one host's sessions
  since the last that showed an effect read as unknown (aiteam.api.wake_push.status.health).
  The key names the host and the oldest push written since that effect, which stays
  put until a push shows an effect again; a degradation after that one is told again.
"""

from __future__ import annotations

from aiteam.api.wake_push import status, switches
from aiteam.services.notices.detectors import DetectContext, Finding, Scope
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import HarnessId

INTRO = "wake_push_intro"
DEGRADED = "wake_push_degraded"
_HARNESS = {"cc": HarnessId.CLAUDE_CODE, "codex": HarnessId.CODEX}
_HOST_NAMES = {HarnessId.CLAUDE_CODE: "Claude Code", HarnessId.CODEX: "Codex"}


class WakePushDetector:
    """E37 for the asking host; E38 for every host whose pushes run and look degraded."""

    name = "wake_push"
    catalog_ids = (INTRO, DEGRADED)
    timing = frozenset({"session_start"})
    hosts = frozenset({"cc", "codex"})
    timeout_s = 0.3

    def applies(self, ctx: DetectContext) -> bool:
        return True  # with nothing live it finds nothing, and an open row clears

    def scope(self, ctx: DetectContext) -> Scope:
        return Scope(keys=(f"{INTRO}:{ctx.host}",), prefixes=(f"{DEGRADED}:",))

    async def detect(self, ctx: DetectContext) -> list[Finding]:
        findings = []
        intro = f"{INTRO}:{ctx.host}"
        if switches.live_for(_HARNESS.get(ctx.host)):
            told = await ctx.repo.list_notice_deliveries(host=ctx.host, keys=[intro])
            if not any(row.confirmed_at is not None for row in told):
                findings.append(Finding(catalog_id=INTRO, key=intro, host=ctx.host))
        store = WakePushStore(ctx.repo.db_url)
        for harness in switches.live():
            state, oldest = await status.health(store, harness, ctx.now)
            if state == "degraded" and oldest is not None:
                findings.append(Finding(catalog_id=DEGRADED, key=f"{DEGRADED}:{harness.value}:{oldest.id}",
                                        params={"host": _HOST_NAMES[harness]}))
        return findings
