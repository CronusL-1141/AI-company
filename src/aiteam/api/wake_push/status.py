"""What the wake push status and diagnostics show, computed when read (design sections 6.4, 7).

* A row's stage as read: ``written`` older than UNKNOWN_AFTER_MINUTES with neither a
  turn nor a read recorded (a turn later than ``observed_turn`` allows is still
  news), or ``attempted`` whose transport never came back in that time, reads as
  ``unknown``. Nothing is written back and no timer runs. The storage counts the
  same rows (aiteam.storage.wake_push, ``without_news``).
* A host's health goes by evidence: ``degraded`` while at least DEGRADED_STREAK of
  the pushes written since a push last showed an effect (the turn or read that made it
  ``observed_turn`` or ``read_confirmed`` was seen) read as ``unknown``. Only a turn
  or a read recorded on them ends it; a write still young does not. The oldest push
  written since that effect names the degradation and stays put until the next
  effect, so E38 is told once per degradation. ``ok`` once a push showed an effect,
  ``idle`` before any did.
* The status of each host: switch, availability and why not, the stages of the last
  24 hours, health; the switch changes kept in the settings file.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from aiteam.api.wake_push import switches
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import HarnessId, WakeDelivery, WakeStage

UNKNOWN_AFTER_MINUTES = 30
DEGRADED_STREAK = 5
WINDOW_HOURS = 24
_ATTEMPTS = (WakeStage.ATTEMPTED, WakeStage.WRITTEN, WakeStage.FAILED, WakeStage.OBSERVED_TURN,
             WakeStage.READ_CONFIRMED, WakeStage.UNKNOWN)


def stage_as_read(row: WakeDelivery, now: datetime) -> str:
    """The row's stage, with ``unknown`` worked out for a write or an attempt left without news."""
    stale = now - timedelta(minutes=UNKNOWN_AFTER_MINUTES)
    if (row.stage == WakeStage.WRITTEN and row.transport_at is not None and row.transport_at < stale
            and row.turn_at is None and row.read_at is None):
        return WakeStage.UNKNOWN.value
    if row.stage == WakeStage.ATTEMPTED and row.reserved_at is not None and row.reserved_at < stale:
        return WakeStage.UNKNOWN.value
    return row.stage


async def health(store: WakePushStore, harness: HarnessId, now: datetime) -> tuple[str, WakeDelivery | None]:
    """(``ok`` / ``degraded`` / ``idle``, the oldest row of the degradation) for the host."""
    stale = now - timedelta(minutes=UNKNOWN_AFTER_MINUTES)
    effect, unknown, oldest = await store.since_last_effect(harness, before=stale)
    if unknown >= DEGRADED_STREAK:
        return "degraded", oldest
    return ("ok" if effect else "idle"), None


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
    for harness, stage, count in await store.without_news(since=since, before=stale_before):
        if harness in stages:
            stages[harness][stage] -= count
            stages[harness][WakeStage.UNKNOWN.value] = stages[harness].get(WakeStage.UNKNOWN.value, 0) + count
    hosts = {}
    for harness in switches.HOSTS:
        counted = {stage: count for stage, count in stages[harness.value].items() if count}
        state, _ = await health(store, harness, now)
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
