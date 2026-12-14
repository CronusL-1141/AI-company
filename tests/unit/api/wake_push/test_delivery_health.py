"""Delivery health through the settings endpoint against an isolated ledger."""

from datetime import timedelta
from uuid import uuid4

import pytest

from aiteam.api import session_presence
from aiteam.api.routes import notices, settings
from aiteam.clock import utc_now
from aiteam.services.notices import detectors
from aiteam.services.notices.detectors.wake_push import WakePushDetector
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import HarnessId, WakeDelivery, WakeStage

from ..identity.world import codex_thread


async def _write(wake, at, harness, *, session_id="target", mention=None, source="channel", idle=None,
                 stage=WakeStage.WRITTEN, body_sent=None, codex_wake_id=None):
    store = WakePushStore(wake.repo.db_url)
    row = WakeDelivery(
        message_id=str(at) + str(stage), message_source=source, project_id=wake.project_id, channel="team:dev",
        mention=mention or session_id, target_harness=harness, target_session_id=session_id, target_idle=idle,
        stage=stage, decided_at=at, reserved_at=at, transport_at=at, body_sent=body_sent, codex_wake_id=codex_wake_id,
        turn_at=at if stage in (WakeStage.OBSERVED_TURN, WakeStage.DELIVERED) else None,
        read_at=at if stage == WakeStage.READ_CONFIRMED else None,
    )
    assert await store.record(row)
    return row.id


async def _status(wake, monkeypatch, at, harness):
    monkeypatch.setattr(settings, "utc_now", lambda: at)
    response = await wake.client.get("/api/settings/wake-push")
    assert response.status_code == 200, response.text
    return response.json()["hosts"][harness.value]


async def _wake_findings(wake, monkeypatch, at):
    # These cases check what E38 decides, not how fast it decides: the production
    # per-detector timeout (0.3s) ran out on a loaded full run and the notice went
    # missing. Allow the whole fresh-fetch budget instead.
    detector = WakePushDetector()
    detector.timeout_s = 3.0
    monkeypatch.setattr(detectors, "REGISTRY", (detector,))
    monkeypatch.setattr(notices, "utc_now", lambda: at)
    response = await wake.client.get("/api/notices", params={"fresh": 1, "language": "zh"})
    assert response.status_code == 200, response.text
    return [item for item in response.json()["items"] if item["design_number"] == "E38"]


async def test_only_five_expired_idle_cc_writes_degrade_health(wake, monkeypatch):
    now = utc_now()
    harness = HarnessId.CLAUDE_CODE
    busy_writes = [
        await _write(wake, now - timedelta(minutes=40, seconds=index), harness, idle=False, body_sent=True)
        for index in range(6)
    ]
    for index in range(4):
        await _write(wake, now - timedelta(seconds=61, milliseconds=index), harness, idle=True, body_sent=True)
    await _write(wake, now - timedelta(seconds=61), harness, idle=True, body_sent=True, mention="target-alias")
    await _write(wake, now - timedelta(seconds=60), harness, idle=True, body_sent=True, session_id="late-thread")

    status = await _status(wake, monkeypatch, now, harness)
    assert status["health"] == "idle"
    assert status["stages_24h"] == {"written": 12}
    store = WakePushStore(wake.repo.db_url)
    await store.record_turn("late-thread", now + timedelta(seconds=1), observed_within_s=60,
                           delivery_sources=frozenset({"channel"}))
    at = now + timedelta(seconds=1)
    assert (await _status(wake, monkeypatch, at, harness))["health"] == "degraded"
    (notice,) = await _wake_findings(wake, monkeypatch, at)
    assert notice["key"] == f"wake_push_degraded:claude-code:{busy_writes[-1]}"

    await _write(wake, now + timedelta(seconds=2), harness, idle=True, body_sent=True, stage=WakeStage.DELIVERED)
    status = await _status(wake, monkeypatch, now + timedelta(seconds=2), harness)
    assert status["health"] == "ok"
    assert status["attempts_24h"] == 13
    assert status["stages_24h"]["delivered"] == 1


async def test_codex_activity_keeps_the_window_present_without_confirming_delivery(wake, monkeypatch):
    thread = codex_thread("5678aaaabbbb")
    await wake.codex_session(thread)
    written = utc_now()
    harness = HarnessId.CODEX
    for index in range(5):
        await _write(wake, written + timedelta(milliseconds=index), harness, session_id=thread, body_sent=True,
                     codex_wake_id=str(uuid4()))

    at = written + timedelta(minutes=10, seconds=1)
    identity = await wake.identity(thread)
    assert await session_presence.of(wake.store, identity, now=at) == "present"
    assert (await _status(wake, monkeypatch, at, harness))["health"] == "idle"

    leader, = await wake.repo.find_session_leaders(thread)
    await wake.repo.update_agent(leader.id, last_active_at=at)
    assert await session_presence.of(wake.store, identity, now=at) == "present"
    assert (await _status(wake, monkeypatch, at, harness))["health"] == "idle"


@pytest.mark.parametrize(("idle", "health", "user_line"), [
    pytest.param(True, "degraded", "最近几次点名唤醒 Codex 会话都没见到效果，Codex 的投递方式可能变了。设置页有详情。",
                 id="idle"),
    pytest.param(False, "idle", None, id="busy-or-interrupted"),
    pytest.param(None, "idle", "最近几次点名唤醒都还没确认送达，设置页有详情", id="unconfirmed"),
])
async def test_codex_health_and_notice_use_state_at_delivery(wake, monkeypatch, idle, health, user_line):
    # Five local inputs are queued, one of which addressed the same session by two aliases.
    harness = HarnessId.CODEX
    thread = codex_thread("7321aaaabbbb")
    written = utc_now()
    wake_ids = [str(uuid4()) for _ in range(5)]
    for index, wake_id in enumerate(wake_ids):
        await _write(wake, written + timedelta(seconds=index), harness, session_id=thread, idle=idle,
                     body_sent=True, codex_wake_id=wake_id)
    await _write(wake, written, harness, session_id=thread, mention="alias", idle=idle,
                 body_sent=True, codex_wake_id=wake_ids[0])

    # Four independent writes have waited ten minutes. The alias does not count twice.
    at = written + timedelta(minutes=10, seconds=3)
    assert (await _status(wake, monkeypatch, at, harness))["health"] == "idle"
    assert await _wake_findings(wake, monkeypatch, at) == []

    # When the fifth deadline is reached, the settings and notice reflect the recorded evidence.
    at += timedelta(seconds=1)
    assert (await _status(wake, monkeypatch, at, harness))["health"] == health
    findings = await _wake_findings(wake, monkeypatch, at)
    assert [item["user_line"] for item in findings] == ([f"[AI Team OS] {user_line}"] if user_line else [])

    # The observed input receipt ends the run and clears any notice on the next refresh.
    response = await wake.client.post("/api/notices/pending", json={
        "host": "codex", "event": "UserPromptSubmit", "session_id": thread, "codex_wake_id": wake_ids[-1],
    })
    assert response.status_code == 200, response.text
    assert (await _status(wake, monkeypatch, at, harness))["health"] == "ok"
    assert await _wake_findings(wake, monkeypatch, at) == []


async def test_w1_codex_pointer_keeps_legacy_health_but_not_activity_based_presence(wake, monkeypatch):
    thread = codex_thread("8234aaaabbbb")
    await wake.codex_session(thread)
    written = utc_now()
    harness = HarnessId.CODEX
    for index in range(5):
        await _write(wake, written + timedelta(milliseconds=index), harness, session_id=thread)

    at = written + timedelta(minutes=11)
    assert await session_presence.of(wake.store, await wake.identity(thread), now=at) == "present"
    assert (await _status(wake, monkeypatch, at, harness))["health"] == "idle"
    assert (await _status(wake, monkeypatch, at + timedelta(minutes=20), harness))["health"] == "degraded"


@pytest.mark.parametrize("effect", [WakeStage.OBSERVED_TURN, WakeStage.READ_CONFIRMED])
async def test_lan_retains_its_health_window_and_historical_effects(wake, monkeypatch, effect):
    now = utc_now()
    harness = HarnessId.CLAUDE_CODE
    for index in range(5):
        await _write(wake, now - timedelta(minutes=2, seconds=index), harness, source="peer")

    assert (await _status(wake, monkeypatch, now, harness))["health"] == "idle"
    at = now + timedelta(minutes=30)
    assert (await _status(wake, monkeypatch, at, harness))["health"] == "degraded"
    await _write(wake, now, harness, stage=effect)
    assert (await _status(wake, monkeypatch, at, harness))["health"] == "ok"
