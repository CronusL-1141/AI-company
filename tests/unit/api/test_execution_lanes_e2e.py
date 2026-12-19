"""Execution lanes end to end: real hook events in, lane and history reads out.

Every assertion reads back across a request (GET) or straight from the database file
with a separate sqlite3 connection. The world (projects, sessions driven through the
real hook endpoint) is tests/unit/api/_lane_world.py.
"""

from __future__ import annotations

import sqlite3
import urllib.parse
from datetime import timedelta
from uuid import uuid4

import pytest

from aiteam.clock import utc_now

from .._dispatch_receipts import agent_input, agent_launched, codex_spawn_completion
from ._lane_world import (
    CHILD_A,
    CHILD_B,
    CHILD_C,
    CHILD_D,
    CHILD_E,
    _agent_ids,
    _busy_session,
    _get,
    _lanes,
    _request,
    _rows,
    _session,
    make_world,
)


@pytest.fixture()
def world(hook_server, tmp_path):
    return make_world(hook_server, tmp_path)


def test_lanes_follow_dispatches_wakes_and_handbacks(world):
    s = _busy_session(world)
    ids = _agent_ids(world, s)
    # A redelivered receipt adds no record (ids derive from the activity row).
    first_call = _rows(world["database"], "SELECT call_id FROM agent_dispatches WHERE subject_host_id = ? AND kind = ?",
                       (CHILD_A, "dispatch"))[0][0]
    tool_input = agent_input("设计稿", "写设计 " * 30)
    s.hook("PostToolUse", tool_name="Agent", tool_input=tool_input, tool_use_id=first_call,
           tool_response=agent_launched(CHILD_A, "设计稿", "写设计 " * 30))
    kinds = dict(_rows(world["database"],
                       "SELECT kind, COUNT(*) FROM agent_dispatches WHERE session_id = ? GROUP BY kind", (s.id,)))
    assert kinds == {"dispatch": 4, "wake": 1, "handback": 2}

    body = _lanes(world, s)
    lanes = {lane["agent_id"]: lane for lane in body["lanes"]}
    assert body["lanes"][0]["agent_id"] == ids["leader"] and body["lanes"][0]["kind"] == "leader"
    assert [lane["agent_id"] for lane in body["lanes"][1:]] == [ids[CHILD_A], ids[CHILD_C], ids[CHILD_B], ids[CHILD_D]]
    a = lanes[ids[CHILD_A]]
    assert (a["title"], a["title_source"], a["parent_agent_id"]) == ("设计稿", "dispatch", ids["leader"])
    assert [m["kind"] for m in a["markers"]] == ["dispatch", "handback", "wake", "handback"]
    assert (a["state"], a["resume_count"], a["failed_calls"]) == ("handed_back", 1, 1)
    assert a["tool_calls"] >= 4 and a["active_ms"] >= 60_000 and a["buckets"]
    assert lanes[ids[CHILD_C]]["parent_agent_id"] == ids[CHILD_A]
    assert (lanes[ids[CHILD_B]]["title"], lanes[ids[CHILD_B]]["state"]) == ("返回体瘦身", "running")
    d = lanes[ids[CHILD_D]]
    assert (d["title"], d["title_source"]) == ("大派工", "dispatch_time_paired")
    assert body["totals"]["lanes_total"] == body["totals"]["lanes_in_window"] == 5
    assert body["totals"]["peak_concurrency"] >= 2 and body["complete"] is True
    assert body["sessions"][0]["leader_agent_id"] == ids["leader"]

    # Not measured is not zero: a measured zero comes back as 0, the rest stay null.
    assert all(lane["output_tokens"] is None and lane["tokens_measured"] is False for lane in body["lanes"])
    assert body["totals"]["lanes_measured"] == 0
    con = sqlite3.connect(world["database"], timeout=5)
    with con:
        con.execute("UPDATE agents SET output_tokens = 0, tokens_measured_at = ? WHERE id = ?",
                    (utc_now().strftime("%Y-%m-%d %H:%M:%S.%f"), ids[CHILD_B]))
    con.close()
    again = {lane["agent_id"]: lane for lane in _lanes(world, s)["lanes"]}
    assert (again[ids[CHILD_B]]["output_tokens"], again[ids[CHILD_B]]["tokens_measured"]) == (0, True)
    assert again[ids[CHILD_A]]["output_tokens"] is None
    assert _lanes(world, s)["totals"]["lanes_measured"] == 1

    detail = _get(world["api"], f"/api/execution/lanes/{ids[CHILD_A]}")
    assert detail["dispatch"]["body_head"].startswith("写设计") and detail["dispatch"]["caller_name"] == "Leader"
    assert detail["handback"]["body_head"] == "第二次交卷"
    assert [(seg["opened_by"], seg["end"] is not None) for seg in detail["segments"]] == [
        ("dispatch", True), ("wake", True)]
    assert detail["usage"]["output_tokens"] is None and detail["usage"]["tokens_metric"] == "usage_sum"

    # The session ends: states follow from facts, without a verdict.
    s.hook("SessionEnd", reason="other")
    ended = {lane["agent_id"]: lane["state"] for lane in _lanes(world, s)["lanes"]}
    assert ended == {ids["leader"]: "ended", ids[CHILD_A]: "handed_back", ids[CHILD_C]: "ended_unreported",
                     ids[CHILD_B]: "ended_unreported", ids[CHILD_D]: "ended_unreported"}


def test_pages_are_stable_while_new_lanes_arrive(world):
    s = _busy_session(world)
    full = [lane["agent_id"] for lane in _lanes(world, s)["lanes"]]
    first = _lanes(world, s, limit=2)
    assert [lane["agent_id"] for lane in first["lanes"]] == full[:2] and first["next_cursor"]
    s.dispatch(CHILD_E, "新派工", "新")  # arrives between two page reads
    seen = [lane["agent_id"] for lane in first["lanes"]]
    cursor = first["next_cursor"]
    while cursor:
        page = _lanes(world, s, limit=2, cursor=cursor)
        seen += [lane["agent_id"] for lane in page["lanes"]]
        cursor = page["next_cursor"]
    assert seen == full + [_agent_ids(world, s)[CHILD_E]]


def test_window_bounds_and_refusals(world):
    s = _busy_session(world)
    now = utc_now()
    before = _lanes(world, s, start=(now - timedelta(days=3)).isoformat(), end=(now - timedelta(days=2)).isoformat())
    assert before["lanes"] == [] and before["totals"]["lanes_total"] == 5
    window = _lanes(world, s, start=(now - timedelta(hours=1)).isoformat(),
                    end=(now + timedelta(minutes=5)).isoformat())
    assert len(window["lanes"]) == 5 and window["window"]["bucket_count"] <= 96
    whole = _lanes(world, s, span="all")
    assert whole["window"]["span_all"] is True and len(whole["lanes"]) == 5
    assert all(index < whole["window"]["bucket_count"] for lane in whole["lanes"] for index, _, _ in lane["buckets"])
    for params in ({"start": now.isoformat()}, {"start": now.isoformat(), "end": (now + timedelta(days=2)).isoformat()},
                   {"span": "all", "start": now.isoformat(), "end": now.isoformat()}, {"cursor": "not-a-cursor"}):
        query = urllib.parse.urlencode({"session_id": s.id, **params})
        assert _request(world["api"], "GET", f"/api/execution/lanes?{query}")[0] == 422, params
    assert _request(world["api"], "GET", "/api/execution/lanes?session_id=nobody")[0] == 404
    assert _request(world["api"], "GET", "/api/execution/lanes/nobody")[0] == 404
    assert _lanes(world, s, live_only="true")["totals"]["lanes_in_window"] < 5


def test_history_rows_summarise_sessions_per_project(world):
    long_session = _busy_session(world)
    long_session.hook("SessionEnd", reason="other")
    short = _session(world)
    short.hook("SessionStart", source="startup")
    short.tool("Bash", {"command": "ls"}, {"stdout": ""})
    short.hook("SessionEnd", reason="other")
    elsewhere = _session(world, "lanes-two")
    elsewhere.hook("SessionStart", source="startup")
    elsewhere.dispatch(CHILD_E, "别的项目", "x")
    elsewhere.hook("SessionEnd", reason="other")

    project, _ = world["projects"]["lanes-one"]
    page = _get(world["api"], f"/api/projects/{project}/session-runs")
    assert page["total"] == 2 and page["complete"] is True
    assert [item["session"]["session_id"] for item in page["items"]] == [short.id, long_session.id]
    short_row, long_row = page["items"]
    assert short_row["kind"] == "session" and short_row["has_subagents"] is False
    assert short_row["session"]["dispatches_total"] == 0 and short_row["session"]["active_ms"] >= 60_000
    assert long_row["has_subagents"] is True and long_row["session"]["dispatches_total"] == 4
    # Nothing measured: the sum is null (not zero) and every subagent carries a reason.
    long_summary = long_row["session"]
    assert long_summary["subagent_output_tokens"] is None and long_summary["dispatches_attributed"] == 0
    assert sum(long_summary["unattributed_reasons"].values()) == 4 and long_summary["strip"]
    assert long_row["session"]["last_active_at"] >= long_row["session"]["started_at"]
    assert long_row["team"]["status"] == "completed"

    only = _get(world["api"], f"/api/projects/{project}/session-runs", only_with_subagents="true")
    assert [item["session"]["session_id"] for item in only["items"]] == [long_session.id] and only["total"] == 1
    first = _get(world["api"], f"/api/projects/{project}/session-runs", limit=1)
    second = _get(world["api"], f"/api/projects/{project}/session-runs", limit=1, cursor=first["next_cursor"])
    assert [first["items"][0]["session"]["session_id"], second["items"][0]["session"]["session_id"]] == [
        short.id, long_session.id] and second["next_cursor"] is None
    other, _ = world["projects"]["lanes-two"]
    assert [i["session"]["session_id"] for i in _get(world["api"], f"/api/projects/{other}/session-runs")["items"]] == [
        elsewhere.id]
    assert _request(world["api"], "GET", "/api/projects/nobody/session-runs")[0] == 404


def _live_members(world: dict) -> dict[str, dict]:
    """Every member Agent Live is given, by OS agent id."""
    teams = _get(world["api"], "/api/teams/dashboard/live-agents")["data"]
    return {member["id"]: member for team in teams for member in team["agents"]}


def test_agent_live_says_what_each_subagent_was_sent_to_do_and_its_latest_step(world):
    s = _busy_session(world)
    ids = _agent_ids(world, s)
    members = _live_members(world)
    step = {host: (members[ids[host]]["dispatch_title"], members[ids[host]]["last_step"]["tool"],
                   members[ids[host]]["last_step"]["target"]) for host in (CHILD_A, CHILD_B, CHILD_C, CHILD_D)}
    assert step == {
        # The hook records a handback's whole input (it names no field to keep).
        CHILD_A: ("设计稿", "SubagentHandback", "{'message': '第二次交卷'}"),
        CHILD_B: ("返回体瘦身", "Read", "/repo/b.py"),
        CHILD_C: ("复现探针", "Grep", "x"),
        # Its receipt was stripped: the dispatch is the one sent closest before it started.
        CHILD_D: ("大派工", "Read", "/repo/d.py"),
    }
    leader = members[ids["leader"]]
    assert leader["dispatch_title"] is None and leader["last_step"]["tool"] == "Agent"


def _codex_observation(root: str, child: str | None = None) -> dict:
    return {"version": 1, "actor_id": child or root, "root_session_id": root,
            "parent_thread_id": root if child else None, "source_kind": "subagent" if child else "cli",
            "agent_name": "Plato" if child else "", "agent_role": "member" if child else "leader",
            "model": "", "transcript_path": "", "cli_version": ""}


def test_codex_spawn_is_paired_with_its_child_by_time(world):
    api, root = world["api"], world["projects"]["lanes-one"][1]
    native, child = str(uuid4()), str(uuid4())

    def codex(event: str, actor: str | None = None, **extra) -> None:
        payload = {"hook_event_name": event, "harness": "codex", "session_id": native, "cwd": str(root),
                   "agent_id": actor or native, "source_observed_at": utc_now().isoformat(),
                   "codex_observation": _codex_observation(native, actor), **extra}
        status, body = _request(api, "POST", "/api/hooks/event", payload)
        assert status == 200, body

    codex("SessionStart", source="startup")
    spawn = codex_spawn_completion()
    tool_input = {**spawn["tool_input"], "task_name": "reviewer", "agent_type": "explorer"}
    codex("PreToolUse", tool_name=spawn["tool_name"], tool_input=tool_input, tool_use_id=spawn["tool_use_id"])
    codex("PostToolUse", tool_name=spawn["tool_name"], tool_input=tool_input, tool_use_id=spawn["tool_use_id"],
          tool_response=spawn["tool_response"])
    codex("PreToolUse", actor=child, tool_name="Bash", tool_input={"command": "true"}, tool_use_id="call_child_1")
    body = _get(api, "/api/execution/lanes", session_id=native)
    lanes = {lane["kind"]: lane for lane in body["lanes"]}
    assert set(lanes) == {"leader", "subagent"}
    sub = lanes["subagent"]
    assert (sub["title"], sub["title_source"], sub["agent_type"], sub["harness"]) == (
        "reviewer", "dispatch_time_paired", "explorer", "codex")
    assert sub["parent_agent_id"] == lanes["leader"]["agent_id"] and sub["state"] == "running"
    detail = _get(api, f"/api/execution/lanes/{sub['agent_id']}")
    assert detail["dispatch"]["paired_by_time"] is True and detail["handback"] is None
    # Agent Live pairs it the same way, beside the child's latest step.
    member = _live_members(world)[sub["agent_id"]]
    assert (member["dispatch_title"], member["last_step"]["tool"], member["last_step"]["target"]) == (
        "reviewer", "Bash", "true")
