"""What the wake push status and diagnostics show, computed when read (design sections 6.4, 7).

* Diagnostics show ``unknown`` for a stale attempt or a stale write with neither a
  turn nor a read recorded. Writes sent while Claude Code was busy have no deadline.
* Health counts missed wakes after the last effect. An idle Claude Code session
  has one minute to start a turn and an idle Codex thread has ten minutes to
  confirm delivery. Codex writes with unknown state can prompt an unconfirmed
  delivery notice. Pointer pushes keep their earlier rule.
* The status of each host: switch, availability and why not, the stages of the last
  24 hours, health; the switch changes kept in the settings file.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from aiteam.api.session_presence import CODEX_SILENCE_SECONDS
from aiteam.api.wake_push import switches
from aiteam.api.wake_push.specs import delivery_sources
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import HarnessId, WakeDelivery, WakeStage

UNKNOWN_AFTER_MINUTES = 30
OBSERVED_TURN_SECONDS = 60
DEGRADED_STREAK = 5
WINDOW_HOURS = 24
_ATTEMPTS = (WakeStage.ATTEMPTED, WakeStage.WRITTEN, WakeStage.FAILED, WakeStage.DELIVERED, WakeStage.OBSERVED_TURN,
             WakeStage.READ_CONFIRMED, WakeStage.UNKNOWN)


def stage_as_read(row: WakeDelivery, now: datetime) -> str:
    """The row's stage, with ``unknown`` worked out for a write or an attempt left without news."""
    stale = now - timedelta(minutes=UNKNOWN_AFTER_MINUTES)
    busy_cc = (row.target_harness == HarnessId.CLAUDE_CODE and row.target_idle is False and row.body_sent is True
               and row.message_source in delivery_sources())
    if (row.stage == WakeStage.WRITTEN and row.transport_at is not None and row.transport_at < stale
            and row.turn_at is None and row.read_at is None and not busy_cc):
        return WakeStage.UNKNOWN.value
    if row.stage == WakeStage.ATTEMPTED and row.reserved_at is not None and row.reserved_at < stale:
        return WakeStage.UNKNOWN.value
    return row.stage


async def health(store: WakePushStore, harness: HarnessId, now: datetime,
                 ) -> tuple[str, WakeDelivery | None, WakeDelivery | None]:
    """Settings state, the oldest row for degradation, and the oldest row for an unconfirmed notice."""
    effect, misses, oldest, unconfirmed = await store.since_last_effect(
        harness, legacy_before=now - timedelta(minutes=UNKNOWN_AFTER_MINUTES),
        idle_before=now - timedelta(seconds=OBSERVED_TURN_SECONDS),
        codex_before=now - timedelta(seconds=CODEX_SILENCE_SECONDS), delivery_sources=delivery_sources(),
        threshold=DEGRADED_STREAK,
    )
    if misses >= DEGRADED_STREAK:
        return "degraded", oldest, None
    return ("ok" if effect else "idle"), None, unconfirmed


async def report(store: WakePushStore, config: dict, now: datetime) -> dict:
    """GET /api/settings/wake-push: each host's switch, availability, last day and health."""
    since = now - timedelta(hours=WINDOW_HOURS)
    stages: dict[str, dict[str, int]] = {harness.value: {} for harness in switches.HOSTS}
    reasons: dict[str, dict[str, int]] = {harness.value: {} for harness in switches.HOSTS}
    for harness, stage, reason, count in await store.outcomes(since=since):
        if harness in stages:
            stages[harness][stage] = stages[harness].get(stage, 0) + count
            if reason:
                reasons[harness][reason] = reasons[harness].get(reason, 0) + count
    stale_before = now - timedelta(minutes=UNKNOWN_AFTER_MINUTES)
    for harness, stage, count in await store.without_news(
        since=since, before=stale_before, delivery_sources=delivery_sources(),
    ):
        if harness in stages:
            stages[harness][stage] -= count
            stages[harness][WakeStage.UNKNOWN.value] = stages[harness].get(WakeStage.UNKNOWN.value, 0) + count
    hosts = {}
    for harness in switches.HOSTS:
        counted = {stage: count for stage, count in stages[harness.value].items() if count}
        state, _, _ = await health(store, harness, now)
        reason = switches.unavailable(harness)
        hosts[harness.value] = {
            "enabled": switches.enabled(harness),
            "available": reason is None,
            "unavailable_reason": reason or "",
            "live": switches.live_for(harness),
            "attempts_24h": sum(counted.get(stage.value, 0) for stage in _ATTEMPTS),
            "stages_24h": counted,
            "reasons_24h": reasons[harness.value],
            "health": state,
        }
    return {"hosts": hosts, "changes": switches.changes(config), "window_hours": WINDOW_HOURS}
