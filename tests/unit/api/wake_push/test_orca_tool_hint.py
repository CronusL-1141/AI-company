"""A live Orca root may learn about pending mentions on its existing completion request."""
import asyncio
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest

from aiteam.api import session_presence
from aiteam.api.wake_push import observer
from aiteam.clock import utc_now
from aiteam.storage import wake_push as wake_push_store
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import HarnessId

from ..identity.world import codex_thread
from .test_window_roster import _observe, _view, _writer

_THREAD = codex_thread("a11c")
_PID = 10874
_START = 12.0
_HEADERS = {"X-Aiteam-Codex-Unread": "1"}
_BUDGET_S = observer._HINT_BUDGET_S


@pytest.fixture(autouse=True)
def _a_busy_machine_is_not_a_late_hint(monkeypatch):
    """The hint's real time limits are for the tests about being late; a loaded test run exceeds them."""
    monkeypatch.setattr(observer, "_HINT_BUDGET_S", 60)
    monkeypatch.setattr(observer, "_HINT_MAX_AGE_S", 60)
    monkeypatch.setattr(wake_push_store, "_HINT_QUERY_TIMEOUT_S", 60)


async def _window(wake, monkeypatch, source="orca"):
    name = await wake.codex_session(_THREAD)
    view = replace(_view(wake, _PID, _THREAD, source=source), window_id=f"{_PID}:{_START}")
    _observe(monkeypatch, [view], [_writer(view)])
    monkeypatch.setattr(session_presence, "codex_host_process", lambda parent: (parent, _START))
    return name


def _completion(wake, turn, **values):
    payload = wake.codex_payload(
        "PostToolUse", _THREAD, tool_name="Bash", tool_use_id=wake.next_call(), turn_id=turn,
        tool_response="fixture private content", codex_parent_pid=_PID,
        _codex_completion_observed_at=utc_now().isoformat(),
    )
    return {**payload, **values}


async def _post(wake, payload, headers=_HEADERS):
    response = await wake.client.post("/api/hooks/event", json=payload, headers=headers)
    response.raise_for_status()
    return response.json()


async def test_long_turn_gets_a_single_pointer_without_confirming_the_queued_wake(wake, monkeypatch):
    # Given two unread channel messages sharing a queue item on an independent Orca window.
    name = await _window(wake, monkeypatch)
    for channel in ("team:first", "team:second"):
        await wake.send([name], channel=channel)
        await wake.settled()
    [(_, pointer)] = wake.transports[HarnessId.CODEX].delivered
    # When the original turn completes a tool, only fixed, addressable metadata is returned.
    turn = str(uuid4())
    result = await _post(wake, _completion(wake, turn))
    assert result["completion_recorded"] is True
    assert result["codex_unread_hint"] == {
        "wake_id": pointer.codex_wake_id, "channel": "team:first", "count": 2, "session_id": _THREAD, "turn_id": turn,
        "reader": name, "project_id": wake.project_id,
    }
    # Then the next tool stays silent. Neither receipt nor read position advanced.
    assert "codex_unread_hint" not in await _post(wake, _completion(wake, turn))
    assert {(row["stage"], row["turn_at"], row["read_at"]) for row in wake.rows()} == {("written", None, None)}
    assert sum(item["count"] for item in (await wake.repo.count_channel_unread(name, wake.project_id))[0]) == 2
    for row in wake.rows():
        page = await wake.get("/api/channels/identities", project_id=wake.project_id, message_id=row["message_id"])
        [receipt] = page["codex_wakes"]["items"]
        assert receipt["state"] == "queued" and not receipt["turn_at"]
        assert "未确认进入回合" in receipt["notice"]
        assert "codex_hint_pending" not in receipt


async def test_without_a_tool_completion_no_hint_is_consumed(wake, monkeypatch):
    name = await _window(wake, monkeypatch)
    await wake.send([name])
    await wake.settled()
    await wake.prompt(_THREAD, "codex")
    before = _completion(wake, str(uuid4()), hook_event_name="PreToolUse")
    assert "codex_unread_hint" not in await _post(wake, before)
    [row] = wake.rows()
    assert row["codex_hint_pending"] == 1 and row["stage"] == "written"
    await wake.restart()
    assert (await _post(wake, _completion(wake, str(uuid4()))))["codex_unread_hint"]["count"] == 1


async def test_the_next_batch_reuses_the_pointer_and_only_new_mentions_are_counted(wake, monkeypatch):
    name = await _window(wake, monkeypatch)
    origin = await wake.send([name, f"@{name}"], channel="team:origin")
    assert origin.status_code == 201, origin.text
    await wake.settled()
    [(_, pointer)] = wake.transports[HarnessId.CODEX].delivered
    turn = str(uuid4())
    first = (await _post(wake, _completion(wake, turn)))["codex_unread_hint"]
    assert first == {
        "wake_id": pointer.codex_wake_id,
        "channel": "team:origin", "count": 1, "session_id": _THREAD, "turn_id": turn,
        "reader": name, "project_id": wake.project_id,
    }
    await wake.restart()
    assert "codex_unread_hint" not in await _post(wake, _completion(wake, turn))
    new_name = "orca-reviewer"
    await wake.declare(_THREAD, codex=True, name=new_name)
    following = await wake.send([new_name], channel="team:next")
    assert following.status_code == 201, following.text
    await wake.settled()
    latest = await _post(wake, _completion(wake, turn))
    assert latest["codex_unread_hint"] == {**first, "reader": new_name}
    assert len(wake.transports[HarnessId.CODEX].delivered) == 1
    read = await wake.get("/api/channels/team:origin/messages", project_id=wake.project_id, wake_id=first["wake_id"])
    assert [(r["id"], r["wake_reader"]) for r in read] == [
        (origin.json()["data"]["id"], name), (following.json()["data"]["id"], new_name),
    ]
    for row in wake.rows():
        assert row["stage"] == "written" and row["turn_at"] is None and not row["body_sent"]
    # Only the actual root prompt can confirm this group.
    response = await wake.client.post("/api/notices/pending", json={
        "host": "codex", "event": "UserPromptSubmit", "session_id": _THREAD, "cwd": str(wake.root),
        "codex_wake_id": first["wake_id"],
    })
    response.raise_for_status()
    assert {row["stage"] for row in wake.rows()} == {"delivered"}
    assert "codex_unread_hint" not in await _post(wake, _completion(wake, turn))


async def test_only_fresh_original_tool_receipts_can_take_a_hint(wake, monkeypatch):
    name = await _window(wake, monkeypatch)
    await wake.send([name])
    await wake.settled()
    turn = str(uuid4())
    stale = (utc_now() - timedelta(seconds=observer._HINT_MAX_AGE_S + 1)).isoformat()
    old = await _post(wake, _completion(wake, turn, _codex_unread_capable=True), headers={})
    assert old["completion_recorded"] and "codex_unread_hint" not in old
    for values in (
        {"hook_event_name": "PreToolUse"}, {"hook_event_name": "Stop"},
        {"_hook_replay": {}}, {"_codex_completion_replay": True},
        {"_codex_completion_observed_at": stale}, {"codex_parent_pid": _PID + 1},
        {"turn_id": "bad"}, {"agent_id": codex_thread("ffff")}, {"codex_observation": None},
    ):
        assert "codex_unread_hint" not in await _post(wake, _completion(wake, turn, **values))
    good = await _post(wake, _completion(wake, turn))
    assert good["codex_unread_hint"]["count"] == 1


@pytest.mark.parametrize("source", ["terminal", "unknown"])
async def test_independent_non_orca_window_gets_the_original_completion_only(wake, monkeypatch, source):
    name = await _window(wake, monkeypatch, source=source)
    await wake.send([name])
    await wake.settled()
    body = await _post(wake, _completion(wake, str(uuid4())))
    assert body["completion_recorded"] and "codex_unread_hint" not in body


async def test_a_delayed_hint_cannot_break_the_completion_or_advance_delivery(wake, monkeypatch):
    name = await _window(wake, monkeypatch)
    await wake.send([name])
    await wake.settled()
    cancelled = asyncio.Event()

    async def blocked(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    with monkeypatch.context() as slow:
        slow.setattr(WakePushStore, "claim_codex_hint", blocked)
        slow.setattr(observer, "_HINT_BUDGET_S", _BUDGET_S)
        async with asyncio.timeout(3):
            response = await _post(wake, _completion(wake, str(uuid4())))
    assert cancelled.is_set()
    assert response["completion_recorded"] and "codex_unread_hint" not in response
    assert wake.outcome(name)[0] == "written"
    assert (await _post(wake, _completion(wake, str(uuid4()))))["codex_unread_hint"]["count"] == 1
