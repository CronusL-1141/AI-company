"""A wake and its unread messages, as a Codex session hears of them over its MCP connection."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import psutil
import pytest
from testlib import jump_loop_clock

from aiteam.api import codex_turn, session_presence
from aiteam.api.codex_hook_adapter import BRIEF
from aiteam.api.codex_turns import CodexTurns
from aiteam.api.turns.facts import Answer
from aiteam.api.wake_push import codex, codex_queue_observation
from aiteam.hooks import session_facts, user_notice
from aiteam.hooks.session_facts import SessionFacts
from aiteam.mcp.codex_hooks import EVENTS
from aiteam.paths import os_data_dir
from aiteam.types import HarnessId

from ..identity.world import codex_thread
from .test_codex_acknowledged import THREAD, _ack, _send, window  # noqa: F401 - shared fixture
from .test_window_roster import _observe, _view, _writer

ROOT, PID, STARTED = codex_thread("a11c"), 10874, 12.0
CODEX = "codex-mcp-client/0.180.0"


class Session:
    """A session's events, answered as the hook channel hands them on."""

    def __init__(self, wake, thread: str) -> None:
        self.wake, self.thread = wake, thread
        self.home = wake.tmp_path / "home" / ".codex"
        self.home.mkdir(exist_ok=True)
        with closing(sqlite3.connect(self.home / "state_5.sqlite")) as state, state:
            state.execute("CREATE TABLE threads (id TEXT, rollout_path TEXT, source TEXT, agent_nickname TEXT,"
                          " agent_role TEXT, cli_version TEXT)")
            state.execute("INSERT INTO threads VALUES (?, '', 'cli', NULL, NULL, '0.180.0')", (thread,))
        self.marked: list[str] = []
        app = SimpleNamespace(state=SimpleNamespace(codex_usage_recorder=SimpleNamespace(mark=self.marked.append)))
        self.turns = CodexTurns(app)

    async def event(self, name: str, *, reached: bool = True, **fields) -> dict:
        request = SimpleNamespace(state=SimpleNamespace(), headers={"user-agent": CODEX})
        said = await self.turns.answer({
            "hook_event_name": name, "session_id": self.thread, "turn_id": str(uuid4()), "cwd": str(self.wake.root),
            "transcript_path": f"{self.home}/sessions/log.jsonl", "model": "m", **fields}, self.thread, request)
        if sent := getattr(request.state, "answer_sent", None):
            await sent(reached)
        return json.loads(said) if said else {}

    async def tool(self, **fields) -> str:
        said = await self.event("PostToolUse", tool_name="Bash", tool_use_id=self.wake.next_call(),
                                tool_input={"command": "ls"}, tool_response="", **fields)
        assert set(said) <= {"hookSpecificOutput"}
        return said.get("hookSpecificOutput", {}).get("additionalContext", "")


@pytest.fixture
async def orca(wake, monkeypatch) -> tuple[Session, str]:
    """A live session in a window that takes no queued input, and its channel name."""
    name = await wake.codex_session(ROOT)
    view = replace(_view(wake, PID, ROOT, source="orca"), window_id=f"{PID}:{STARTED}")
    _observe(monkeypatch, [view], [_writer(view)])
    monkeypatch.setattr(session_presence, "codex_host_process", lambda parent: (parent, STARTED) if parent else None)
    [leader] = await wake.repo.find_session_leaders(ROOT)
    await wake.repo.update_agent(leader.id, codex_host_pid=PID, codex_host_started_at=STARTED)
    return Session(wake, ROOT), name


async def test_a_finished_tool_call_tells_once_of_unread_messages(wake, orca) -> None:
    session, name = orca
    await wake.send([name], channel="team:first")
    await wake.settled()
    [(_, pointer)] = wake.transports[HarnessId.CODEX].delivered
    assert await session.event("PreToolUse", tool_name="Bash", tool_use_id="call_x", tool_input={}) == {}
    # The words of the process it replaces (codex_completion_delivery._unread_context).
    assert await session.tool() == (
        f'AI Team OS 有 1 条新的未读点名。可用 channel_read(channel="team:first", '
        f'wake_id="{pointer.codex_wake_id}", limit=200) 读取。'
        "若已读条数少于 total，保留起始频道和 wake_id，用累计已读条数作为 wake_offset 续读。读完所有页再确认。\n"
        f'每个实际返回的频道只调用一次 channel_read_ack(channel=<channel>, reader="{name}", '
        f'project_id="{wake.project_id}", last_read_at=<created_at>)。'
        "last_read_at 填本频道实际读到的最后一条消息的 created_at。"
        "先补读本项目、本频道收件箱里更早或同一时刻的未读。")
    assert await session.tool() == ""
    assert set(session.marked) == {f"{session.home}/sessions/log.jsonl"}
    [leader] = await wake.repo.find_session_leaders(ROOT)
    assert (leader.codex_host_pid, leader.codex_home_dir) == (PID, str(session.home))


@pytest.mark.parametrize("process, known", [
    pytest.param(lambda own: (os.getpid(), own), os.getpid(), id="the-one-the-start-ran-in"),
    pytest.param(lambda own: (os.getpid(), own - 60), PID, id="its-number-went-to-another"),
    pytest.param(lambda own: (2**31 - 1, own), PID, id="gone"),
    pytest.param(lambda own: (0, 0.0), PID, id="not-known"),
])
async def test_the_host_process_is_the_one_the_sessions_start_named(orca, process, known) -> None:
    """The row's own, from an earlier start that reached the service, is what is left without it."""
    session, _ = orca
    pid, started = process(psutil.Process().create_time())
    session_facts.save(os_data_dir(), None, ROOT, SessionFacts(host_pid=pid, host_started=started))
    await session.tool()
    [leader] = await session.wake.repo.find_session_leaders(ROOT)
    assert leader.codex_host_pid == known


async def test_a_reviews_tool_call_leaves_the_unread_messages_to_its_session(wake, orca) -> None:
    session, name = orca
    await wake.send([name])
    await wake.settled()
    review = codex_thread("a4e1")
    with closing(sqlite3.connect(session.home / "state_5.sqlite")) as state, state:
        state.execute("INSERT INTO threads VALUES (?, '', ?, NULL, NULL, '')",
                      (review, json.dumps({"subagent": "review"})))
    request = SimpleNamespace(state=SimpleNamespace(), headers={"user-agent": CODEX})
    assert await session.turns.answer({
        "hook_event_name": "PostToolUse", "session_id": ROOT, "turn_id": str(uuid4()), "cwd": str(wake.root),
        "tool_name": "Bash", "tool_use_id": "call_r", "tool_input": {}, "tool_response": ""}, review, request) == ""
    assert await session.tool() != ""


def _start_without_the_service() -> None:
    """What the start hook leaves when it finds no service: its notices and memories are owed."""
    opening = user_notice.begin_start("codex", THREAD, "startup")
    fetched = user_notice.Fetched.of("unreachable", start_source="startup")
    user_notice.finish("codex", THREAD, user_notice.settle(
        "codex", "startup", opening, fetched, user_notice.decide("codex", "startup", opening, fetched),
        delivered=True))


@pytest.mark.parametrize("read_already", [True, False], ids=["read", "unread"])
async def test_a_wake_message_with_nothing_left_to_read_ends_its_turn(
        wake, window, monkeypatch, read_already) -> None:  # noqa: F811 - the shared fixture
    session = Session(wake, THREAD)
    _start_without_the_service()
    message = await _send(wake, window)
    [row] = wake.rows()
    pointer = window.pending[row["queue_item_id"]]
    if read_already:
        with monkeypatch.context() as unreachable:  # the queued copy could not be taken back
            unreachable.setattr(codex, "withdraw", AsyncMock(return_value=set()))
            await _ack(wake, window, message)
    turn = str(uuid4())
    monkeypatch.setattr(codex_turn, "observe", lambda _: SimpleNamespace(id=turn, state="running", queued=True))
    monkeypatch.setattr(codex_queue_observation, "still_queued", lambda *_: False)
    said = await session.event("UserPromptSubmit", prompt=pointer, turn_id=turn)
    if read_already:
        assert said == {"continue": False}
        said = await session.event("UserPromptSubmit", prompt="开工")  # what the start owes waited for this one
        assert "channel_read(" not in said["hookSpecificOutput"]["additionalContext"]
    else:
        text = said["hookSpecificOutput"]["additionalContext"]
        assert "channel_read(" in text and row["codex_wake_id"] in text
        assert wake.rows()[0]["turn_at"], "the message reached its turn"
    assert BRIEF.ready in said["hookSpecificOutput"]["additionalContext"]
    again = await session.event("UserPromptSubmit", prompt="继续")
    assert BRIEF.ready not in json.dumps(again, ensure_ascii=False)


@pytest.mark.parametrize("gives_up", ["answered-with-nothing", "call-taken-back"])
async def test_an_answer_nobody_waits_for_any_more_was_not_said(wake, monkeypatch, gives_up) -> None:
    asked, ready, told = asyncio.Event(), asyncio.Event(), asyncio.Queue()

    async def slow(*_) -> Answer:
        asked.set()
        await ready.wait()
        return Answer(sent=told.put)

    monkeypatch.setattr(CodexTurns, "_prompt", slow)
    turns = CodexTurns(SimpleNamespace(state=SimpleNamespace()))
    payload = {"hook_event_name": "UserPromptSubmit", "session_id": ROOT}
    call = asyncio.create_task(turns.answer(payload, ROOT, SimpleNamespace(state=SimpleNamespace())))
    await asyncio.wait_for(asked.wait(), 30)
    if gives_up == "call-taken-back":
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
    else:
        await jump_loop_clock(EVENTS["UserPromptSubmit"].timeout_s)
        assert await call == ""
    ready.set()
    assert await asyncio.wait_for(told.get(), 30) is False
