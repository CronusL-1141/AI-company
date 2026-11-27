"""The parts of the lane read model that need no database: windows, states, pairing, segments.

Times are fixed instants with an injected "now"; the database path is covered end to
end in tests/unit/api/test_execution_lanes_e2e.py.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from aiteam.services import execution_lanes as lanes
from aiteam.types import (
    LANE_IDLE_AFTER_SECONDS,
    LANE_MAX_BUCKETS,
    Agent,
    AgentDispatch,
    AgentStatus,
    DispatchKind,
    HarnessId,
    LaneMarkerKind,
    LaneState,
)

T0 = datetime(2026, 11, 20, 3, 1, 7, tzinfo=UTC)


def _agent(name: str, *, role: str = "os-builder", host: str | None = None, born: datetime = T0,
           last: datetime | None = None, status: AgentStatus = AgentStatus.BUSY,
           harness: HarnessId = HarnessId.CLAUDE_CODE) -> Agent:
    return Agent(id=f"id-{name}", team_id="team", name=name, role=role, status=status, session_id="s",
                 cc_tool_use_id=host, created_at=born, last_active_at=last or born, harness=harness)


def _record(kind: DispatchKind, at: datetime, subject: str | None = None, *, title: str = "",
            harness: HarnessId = HarnessId.CLAUDE_CODE, caller: str = "id-leader") -> AgentDispatch:
    return AgentDispatch(id=f"{kind}-{at.isoformat()}-{subject}", session_id="s", kind=kind, subject_host_id=subject,
                         occurred_at=at, title=title, harness=harness, caller_agent_id=caller)


@pytest.mark.parametrize("hours", [0.25, 1, 6, 24, 24 * 11], ids=["15m", "1h", "6h", "24h", "11d"])
def test_windows_are_aligned_and_never_exceed_the_bucket_cap(hours):
    window = lanes.aligned_window(T0, T0 + timedelta(hours=hours))
    assert window.bucket_count <= LANE_MAX_BUCKETS
    assert window.start <= T0 and window.end >= T0 + timedelta(hours=hours)
    assert window.start.timestamp() % window.bucket_seconds == 0
    assert window.end - window.start == timedelta(seconds=window.bucket_seconds * window.bucket_count)


def test_default_window_ends_at_the_last_activity_or_now_while_running():
    quiet = [_agent("leader", role="leader", status=AgentStatus.WAITING, last=T0 + timedelta(days=3))]
    window = lanes.default_window(quiet, now=T0 + timedelta(days=9))
    assert window.start <= T0 + timedelta(days=3) - timedelta(hours=6) and window.end >= T0 + timedelta(days=3)
    assert window.end < T0 + timedelta(days=3, hours=1)
    running = lanes.default_window(quiet + [_agent("child")], now=T0 + timedelta(days=9))
    assert running.end >= T0 + timedelta(days=9)


def test_states_are_facts_not_verdicts():
    now = T0 + timedelta(hours=1)
    recent = _agent("a", last=now - timedelta(seconds=LANE_IDLE_AFTER_SECONDS - 1))
    assert lanes.lane_state(recent, None, now) == (LaneState.RUNNING, None)
    quiet = _agent("a", last=now - timedelta(minutes=22))
    assert lanes.lane_state(quiet, None, now) == (LaneState.IDLE, 22 * 60_000)
    stopped = _agent("a", status=AgentStatus.OFFLINE, last=now - timedelta(minutes=5))
    assert lanes.lane_state(stopped, None, now)[0] is LaneState.ENDED_UNREPORTED
    codex = _agent("a", status=AgentStatus.OFFLINE, harness=HarnessId.CODEX)
    assert lanes.lane_state(codex, None, now)[0] is LaneState.ENDED
    leader = _agent("leader", role="leader", status=AgentStatus.WAITING, last=now - timedelta(minutes=30))
    assert lanes.lane_state(leader, None, now) == (LaneState.IDLE, 30 * 60_000)


def test_a_handback_ends_the_lane_until_the_next_wake():
    now = T0 + timedelta(hours=1)
    child = _agent("a", host="h-a", last=T0 + timedelta(minutes=10, seconds=30))
    records = [_record(DispatchKind.DISPATCH, T0, "h-a"),
               _record(DispatchKind.HANDBACK, T0 + timedelta(minutes=10), "h-a")]
    marks = lanes.assign_records([child], records)[child.id]
    # Still busy for a moment after its handback (the host's stop comes later): handed back.
    assert lanes.lane_state(child, marks, now)[0] is LaneState.HANDED_BACK
    woken = lanes.assign_records([child], [*records, _record(DispatchKind.WAKE, T0 + timedelta(minutes=20), "h-a")])
    awake = child.model_copy(update={"last_active_at": now - timedelta(seconds=5)})
    assert lanes.lane_state(awake, woken[child.id], now)[0] is LaneState.RUNNING
    assert [(s.opened_by, s.end is not None) for s in lanes.lane_segments(woken[child.id])] == [
        (LaneMarkerKind.DISPATCH, True), (LaneMarkerKind.WAKE, False)]


def test_dispatches_without_an_id_pair_with_the_nearest_child_of_the_same_host():
    first = _agent("first", host="h1", born=T0 + timedelta(seconds=3), harness=HarnessId.CODEX)
    second = _agent("second", host="h2", born=T0 + timedelta(seconds=40), harness=HarnessId.CODEX)
    late = _agent("late", host="h3", born=T0 + timedelta(minutes=10), harness=HarnessId.CODEX)
    cc = _agent("cc", host="h4", born=T0 + timedelta(seconds=39))
    records = [_record(DispatchKind.DISPATCH, T0, title="one", harness=HarnessId.CODEX),
               _record(DispatchKind.DISPATCH, T0 + timedelta(seconds=38), title="two", harness=HarnessId.CODEX)]
    marks = lanes.assign_records([first, second, late, cc], records)
    assert (marks[first.id].dispatch.title, marks[first.id].paired_by_time) == ("one", True)
    assert marks[second.id].dispatch.title == "two"
    assert marks[late.id].dispatch is None and marks[cc.id].dispatch is None


def test_a_record_naming_its_agent_is_never_taken_by_time():
    child = _agent("a", host="h-a", born=T0 + timedelta(seconds=1))
    other = _agent("b", host="h-b", born=T0 + timedelta(seconds=2))
    marks = lanes.assign_records([child, other], [_record(DispatchKind.DISPATCH, T0, "h-a", title="named")])
    assert (marks[child.id].dispatch.title, marks[child.id].paired_by_time) == ("named", False)
    assert marks[other.id].dispatch is None


def test_cursors_round_trip_and_reject_foreign_text():
    assert lanes.decode_cursor(lanes.encode_cursor(T0, "id-a")) == (T0, "id-a")
    with pytest.raises(lanes.CursorError):
        lanes.decode_cursor("not-a-cursor")
