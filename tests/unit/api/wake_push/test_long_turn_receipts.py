"""The sender's lookup distinguishes transport acceptance from turn intake."""

import json
import os
import sqlite3
import sys
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from aiteam.api import codex_turn, codex_windows, session_presence
from aiteam.api.routes import channels
from aiteam.api.wake_push.transport import TransportResult
from aiteam.clock import utc_now
from aiteam.types import HarnessId, WakeStage

from ..codex_layout import make_codex_home
from ..identity.world import codex_thread

_NOW = datetime(2026, 12, 14, 19, tzinfo=UTC)
_TURN = "01a26655-59ac-7d91-9f58-dc918a91a260"


def _lifecycle(event, at, turn_id=_TURN):
    return {"type": "event_msg", "timestamp": at.isoformat(), "payload": {"type": event, "turn_id": turn_id}}


def _sleep_call(arguments='{"duration_ms": 67000}', *, namespace="clock"):
    return {"type": "response_item", "payload": {
        "type": "function_call", "namespace": namespace, "name": "sleep", "call_id": "timer",
        "arguments": arguments,
    }}


def _write_record(path, thread, *records):
    header = {"type": "session_meta", "payload": {"id": thread}}
    path.write_text("".join(json.dumps(record) + "\n" for record in (header, *records)), encoding="utf-8")


def _native_record(home, monkeypatch, *, state_open=True):
    if sys.platform not in {"darwin", "linux"}:
        pytest.skip("requires the native Codex writer and no-follow file checks")
    thread = codex_thread("b001")
    path = (home / "sessions").resolve() / "2026" / "12" / "14" / f"rollout-2026-12-14T17-00-00-{thread}.jsonl"
    path.parent.mkdir(parents=True)
    state = home / "state_5.sqlite"
    with closing(sqlite3.connect(state)) as database, database:
        database.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, archived INTEGER, "
                         "thread_source TEXT, attached_thread_parent_id TEXT)")
        database.execute("INSERT INTO threads VALUES (?, ?, 0, 'user', NULL)", (thread, str(path)))
    writer = codex_windows.WindowTarget(thread, os.getpid(), 1.0, "standalone", home, home, None)
    process = SimpleNamespace(open_files=lambda: [SimpleNamespace(path=str(state))] if state_open else [])

    def verify(pid, started=None, *, native=False, live=False):
        if pid != writer.pid or started not in (None, writer.process_start_token):
            raise codex_windows.ProcessChangedError("test writer identity changed")
        return codex_windows.VerifiedProcess(process, writer.process_start_token, "/bin/codex" if native else None)

    monkeypatch.setattr(codex_windows, "verified_process", verify)
    monkeypatch.setattr(codex_turn, "utc_now", lambda: _NOW, raising=False)
    return writer, path


@pytest.fixture
def native_record(profile_home, monkeypatch):
    return _native_record(profile_home, monkeypatch)


def test_idle_observation_recovers_the_last_completed_turn_without_an_open_db(profile_home, monkeypatch):
    writer, path = _native_record(profile_home, monkeypatch, state_open=False)
    _write_record(path, writer.thread_id, _lifecycle("task_started", _NOW), _lifecycle("task_complete", _NOW))
    turn = codex_turn.observe(writer)
    assert turn is not None and turn.id == _TURN and turn.state == "idle"


@pytest.mark.parametrize("spelling", ["physical", "account"])
def test_linked_sessions_recognize_a_dequeued_turn(tmp_path, monkeypatch, spelling):
    writer, path = _native_record(make_codex_home(tmp_path, linked=True), monkeypatch)
    if spelling == "account":
        alias = writer.codex_home / "sessions" / path.relative_to(tmp_path.resolve() / ".codex" / "sessions")
        with closing(sqlite3.connect(writer.codex_home / "state_5.sqlite")) as database, database:
            database.execute("UPDATE threads SET rollout_path = ?", (str(alias),))
    started = _lifecycle("task_started", _NOW)
    started["payload"]["turn_attribution"] = {"turn_id": _TURN, "turn_trigger": "queue"}
    _write_record(path, writer.thread_id, started)
    turn = codex_turn.observe(writer)
    assert turn is not None and turn.id == _TURN and turn.state == "running" and turn.queued


@pytest.mark.parametrize("case", [
    "wrong-root", "switched-root", "replaced-file", "linked-file", "wrong-thread", "linked-subdir",
])
def test_a_linked_sessions_root_does_not_authorize_other_records(tmp_path, monkeypatch, case):
    writer, path = _native_record(make_codex_home(tmp_path, linked=True), monkeypatch)
    sessions = writer.codex_home / "sessions"
    other = tmp_path.resolve() / "other"
    other.mkdir()
    _write_record(path, codex_thread("dead") if case == "wrong-thread" else writer.thread_id,
                  _lifecycle("task_started", _NOW))

    def switch_root():
        sessions.unlink()
        sessions.symlink_to(other, target_is_directory=True)

    if case == "wrong-root":
        switch_root()
    elif case in {"switched-root", "replaced-file"}:
        read = codex_turn._record_tail

        def read_and_switch(*args):
            records = read(*args)
            if case == "switched-root":
                switch_root()
            else:
                original = path.rename(path.with_name("original.jsonl"))
                path.write_bytes(original.read_bytes())
            return records

        monkeypatch.setattr(codex_turn, "_record_tail", read_and_switch)
    elif case == "linked-file":
        path.symlink_to(path.rename(path.with_name("original.jsonl")))
    elif case == "linked-subdir":
        (path.parent / "day").symlink_to(other, target_is_directory=True)
        path.rename(other / path.name)
        with closing(sqlite3.connect(writer.codex_home / "state_5.sqlite")) as database, database:
            database.execute("UPDATE threads SET rollout_path = ?", (str(path.parent / "day" / path.name),))
    assert codex_turn.observe(writer) is None


@pytest.mark.parametrize("source,matched", [("queue", True), ("user", True), ("queue", False)])
def test_only_a_queue_trigger_for_the_current_native_turn_is_queue_evidence(native_record, source, matched):
    writer, path = native_record
    event = _lifecycle("task_started", _NOW)
    event["payload"]["turn_attribution"] = {"turn_id": _TURN if matched else "another", "turn_trigger": source}
    _write_record(path, writer.thread_id, event)
    assert codex_turn.observe(writer).queued is (source == "queue" and matched)


@pytest.mark.parametrize("events,state", [
    ((), "running"), (("task_complete",), "idle"), (("turn_aborted",), "interrupted"),
], ids=["running", "complete", "interrupted"])
def test_observe_reports_the_exact_root_lifecycle(native_record, events, state):
    # Given an isolated writer with exactly one owned native state database and rollout.
    # Then only its correlated lifecycle determines the current turn and its start.
    writer, path = native_record
    began = _NOW - timedelta(hours=2)
    stale_end = _lifecycle("task_complete", _NOW - timedelta(hours=1), codex_thread("cccc"))
    _write_record(path, writer.thread_id, _lifecycle("task_started", began), stale_end,
                  *(_lifecycle(event, _NOW - timedelta(seconds=20)) for event in events))
    turn = codex_turn.observe(writer)
    assert turn is not None
    assert (turn.id, turn.state, turn.started_at, turn.sleep_requested_ms) == (_TURN, state, began, None)


@pytest.mark.parametrize("case", ["pending", "out-of-range", "other-tool", "completed", "output", "prior-turn"])
def test_observe_reports_only_an_unfinished_native_sleep_request_in_the_current_turn(native_record, case):
    writer, path = native_record
    began = _NOW - timedelta(minutes=2)
    call = _sleep_call()
    tail = []
    if case == "completed":
        tail.append({"type": "event_msg", "payload": {"type": "item_completed", "thread_id": writer.thread_id,
                    "turn_id": _TURN, "item": {"type": "Extension", "kind": "clock.sleep", "id": "timer"}}})
    elif case == "output":
        tail.append({"type": "response_item", "payload": {"type": "function_call_output", "call_id": "timer"}})
    elif case == "prior-turn":
        tail.append(_lifecycle("task_started", _NOW - timedelta(seconds=1), codex_thread("b00a")))
    elif case == "other-tool":
        call = _sleep_call(namespace="foreign_mcp")
    elif case == "out-of-range":
        call = _sleep_call('{"duration_ms": 43200001}')
    _write_record(path, writer.thread_id, _lifecycle("task_started", began), call, *tail)
    turn = codex_turn.observe(writer)
    assert turn is not None and turn.state == "running"
    assert turn.sleep_requested_ms == (67000 if case == "pending" else None)


@pytest.mark.parametrize("problem", ["foreign-header", "partial-tail", "symlink"])
def test_observe_withholds_evidence_from_an_unverified_record(native_record, problem):
    writer, path = native_record
    thread = codex_thread("dead") if problem == "foreign-header" else writer.thread_id
    _write_record(path, thread, _lifecycle("task_started", _NOW - timedelta(seconds=10)))
    if problem == "partial-tail":
        with path.open("ab") as stream:
            stream.write(b'{"type": "event_msg",')
    if problem == "symlink":
        real_path = path.rename(path.with_suffix(".other"))
        path.symlink_to(real_path)
    assert codex_turn.observe(writer) is None


async def _send_and_lookup(wake, thread, result):
    name = await wake.codex_session(thread)
    wake.transports[HarnessId.CODEX].result = result
    response = await wake.send([name])
    assert response.status_code == 201
    await wake.settled()
    data = await wake.get("/api/channels/identities", **response.json()["wake_lookup"])
    [delivery] = data["codex_wakes"]["items"]
    return delivery


async def test_steer_receipt_explains_the_append_while_waiting_for_intake(wake, monkeypatch):
    # Given a steer acknowledged by the target app server.
    # When the sender follows the persisted message's lookup.
    # Then the confirmed append and the still-unconfirmed intake are both visible.
    at = utc_now() + timedelta(seconds=75)
    monkeypatch.setattr(session_presence, "utc_now", lambda: at)
    result = TransportResult(WakeStage.WRITTEN, codex_route="steer", target_idle=False)
    delivery = await _send_and_lookup(wake, codex_thread("b001"), result)
    assert (delivery["state"], delivery["turn_at"], delivery["queued_at"]) == ("accepted", None, None)
    assert "已追加到当前回合" in delivery["notice"]
    assert "睡眠提前结束" in delivery["notice"]
    assert "提示钩子确认" in delivery["notice"]
    assert f"已等待 {delivery['age_seconds']} 秒" in delivery["notice"]


async def test_send_reports_a_live_turn_before_confirmation(wake, native_record, monkeypatch):
    # Receipt expiry is tested separately. Here the first response must reuse the selected writer.
    monkeypatch.setattr(channels, "_WAKE_RECEIPT_SECONDS", 3)
    writer, path = native_record
    wake.windows[writer.thread_id] = (replace(writer, cwd=wake.root),)
    _write_record(path, writer.thread_id, _lifecycle("task_started", _NOW - timedelta(minutes=2)), _sleep_call())
    recipient = await wake.codex_session(writer.thread_id)
    result = await wake.send([recipient])
    await wake.settled()
    [delivery] = result.json()["codex_wakes"]["items"]
    assert delivery["target_turn"]["id"] == _TURN
    assert delivery["target_turn"]["elapsed_seconds"] == 120
    assert delivery["target_turn"]["sleep_requested_ms"] == 67000
    assert delivery["turn_at"] is None


async def test_single_queue_lookup_reports_the_running_turn_and_its_own_age(wake, native_record, monkeypatch):
    # Given a queued mention to an independent window and its owned native record.
    # When a sender looks up this message, the age of this one and the running turn differ.
    # A whole-roster query retains the receipt without asking for the target's turn.
    writer, path = native_record
    wake.windows[writer.thread_id] = (replace(writer, cwd=wake.root),)
    began = _NOW - timedelta(minutes=10)
    _write_record(path, writer.thread_id, _lifecycle("task_started", began), _sleep_call(),
                  {"type": "response_item", "payload": {"type": "message", "content": "private-fixture-body"}})
    lookup_at = utc_now() + timedelta(seconds=75)
    monkeypatch.setattr(session_presence, "utc_now", lambda: lookup_at)
    result = TransportResult(WakeStage.WRITTEN, codex_route="queue_only", queue_item_id=str(uuid4()))
    lookup = await _send_and_lookup(wake, writer.thread_id, result)
    assert "已追加" not in lookup["notice"]
    assert lookup["state"] == "queued" and lookup["turn_at"] is None
    assert lookup["target_turn"] == {"id": _TURN, "state": "running", "observed_at": _NOW.isoformat(),
                                     "started_at": began.isoformat(), "elapsed_seconds": 600,
                                     "sleep_requested_ms": 67000}
    assert "回合已运行 600 秒" in lookup["notice"] and "预计可见时间未知" in lookup["notice"]
    assert "睡眠请求时长 67 秒，开始和结束时间未知" in lookup["notice"]
    assert "private-fixture-body" not in str(lookup)
    roster = await wake.get("/api/channels/identities", project_id=wake.project_id, include_wakes=True)
    [pending] = roster["codex_wakes"]["items"]
    assert "target_turn" not in pending

    # The same thread can later appear under a different window. This receipt names the earlier one.
    def replaced_window(*, refresh=False):
        snapshot = wake.window_snapshot(refresh=refresh)
        return replace(snapshot, windows=tuple(replace(view, window_id="replacement") for view in snapshot.windows))

    monkeypatch.setattr(codex_windows, "discover", replaced_window)
    later = await wake.get("/api/channels/identities", project_id=wake.project_id, message_id=lookup["message_id"])
    [moved] = later["codex_wakes"]["items"]
    assert "target_turn" not in moved and "目标回合状态未知" in moved["notice"]
