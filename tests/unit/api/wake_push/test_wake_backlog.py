"""The channel roster reports the receiving session's persisted wake backlog."""

from datetime import timedelta

from aiteam.api.codex_windows import WindowSnapshot
from aiteam.clock import utc_now

from ..identity.world import codex_thread


async def test_roster_counts_physical_wakes_for_each_receiving_session(wake, monkeypatch):
    # Given two receiving sessions with different submission times and a third with no wakes.
    first, second, idle = (codex_thread(tail) for tail in ("9c01", "9c02", "9c03"))
    first_name, second_name, _ = [await wake.codex_session(thread) for thread in (first, second, idle)]
    sent_at = utc_now()
    monkeypatch.setattr("aiteam.api.wake_push.entry.utc_now", lambda: sent_at)
    await wake.send([first_name], channel="team:first")
    await wake.settled()
    sent_at += timedelta(seconds=20)
    await wake.declare(first, codex=True, name="first-queue-owner")
    await wake.send(["first-queue-owner"], channel="team:merged")
    await wake.settled()
    await wake.send([second_name], channel="team:second")
    await wake.settled()

    # When a different API process reads the roster after the two submissions.
    await wake.restart()
    checked_at = sent_at + timedelta(seconds=53)
    monkeypatch.setattr("aiteam.api.session_presence.utc_now", lambda: checked_at)
    data = await wake.get("/api/channels/identities", project_id=wake.project_id)

    # Then merged messages count once and each recipient keeps its own age.
    assert "codex_wakes" not in data
    assert {row["codex_window"]["thread_id"]: (row["pending_wakes"], row["oldest_pending_seconds"])
            for row in data["items"]} == {first: (1, 73), second: (1, 53), idle: (0, 0)}


async def test_roster_retires_a_closed_wake_at_the_deadline_only_with_complete_presence(wake, monkeypatch):
    # Given one recorded wake whose recipient's window has closed.
    name = await wake.codex_session(codex_thread("9c04"))
    sent_at = utc_now()
    monkeypatch.setattr("aiteam.api.wake_push.entry.utc_now", lambda: sent_at)
    sent = await wake.send([name])
    await wake.settled()
    wake.windows.clear()

    checked_at = sent_at + timedelta(seconds=599)
    monkeypatch.setattr("aiteam.api.session_presence.utc_now", lambda: checked_at)
    [target] = await wake.roster(include_history=True)
    assert (target["presence"], target["pending_wakes"], target["oldest_pending_seconds"]) == ("absent", 1, 599)

    # When the confirmation deadline is reached, the wake leaves the backlog.
    checked_at += timedelta(seconds=1)
    [target] = await wake.roster(include_history=True)
    assert (target["pending_wakes"], target["oldest_pending_seconds"]) == (0, 0)
    detail = await wake.get("/api/channels/identities", **sent.json()["wake_lookup"])
    [receipt] = detail["codex_wakes"]["items"]
    assert receipt["state"] == "window_closed"

    # Then an incomplete scan preserves the pending receipt in the roster.
    monkeypatch.setattr("aiteam.api.codex_windows.discover", lambda **_: WindowSnapshot({}, False))
    [target] = await wake.roster(include_history=True)
    assert (target["presence"], target["pending_wakes"], target["oldest_pending_seconds"]) == ("unknown", 1, 600)
