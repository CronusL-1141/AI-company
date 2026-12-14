"""E37 wake_push_intro and E38 wake_push_degraded: the two wake push notices.

* E37, once per host: at a session start while that host's wake push runs (switch on,
  available here, a transport for it in this build). A host whose pushes do not run
  is told nothing. Once the line was delivered to that host the detector stops
  returning it, as E32 does.
* E38, once per run: enough independent deliveries have missed the host's wake
  deadline since the last effect (aiteam.api.wake_push.status.health). For Codex
  deliveries with unknown state at submission, the notice describes pending
  confirmations. The host and oldest row identify a run.
"""

from __future__ import annotations

from aiteam.api.wake_push import status, switches
from aiteam.services.notices.detectors import DetectContext, Finding, Scope, pending_host_introduction
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import HarnessId

INTRO = "wake_push_intro"
DEGRADED = "wake_push_degraded"
_HARNESS = {"cc": HarnessId.CLAUDE_CODE, "codex": HarnessId.CODEX}
_HOST_NAMES = {HarnessId.CLAUDE_CODE: "Claude Code", HarnessId.CODEX: "Codex"}


class WakePushDetector:
    """E37 for the asking host and E38 for hosts with repeated wake delivery issues."""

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
        if switches.live_for(_HARNESS.get(ctx.host)):
            findings.extend(await pending_host_introduction(ctx, INTRO))
        store = WakePushStore(ctx.repo.db_url)
        for harness in switches.live():
            _, degraded, unconfirmed = await status.health(store, harness, ctx.now)
            if degraded is not None:
                suffix = degraded.id
                variant = ""
            elif unconfirmed is not None:
                suffix = f"unconfirmed:{unconfirmed.id}"
                variant = "unconfirmed"
            else:
                continue
            findings.append(Finding(catalog_id=DEGRADED, key=f"{DEGRADED}:{harness.value}:{suffix}",
                                    variant=variant, params={"host": _HOST_NAMES[harness]}))
        return findings
