"""POST /api/hooks/cc: what Claude Code gets back when something is wrong, and one row for two deliveries.

The rows and answers of every event are compared with the forwarding script's in
tests/integration/test_cc_hook_entries.py.
"""

from __future__ import annotations

import asyncio
import builtins
import io
import json
import os
import re
import threading
import traceback

import pytest
from testlib import use_home

from aiteam import paths
from aiteam.api import cc_tool_followups, middleware
from aiteam.hooks import http_hooks, session_facts
from tests.unit.api.test_hook_receipts import SESSION, _pre, env  # noqa: F401 - the fixture
from tests.unit.hooks.test_agent_watermark import HANDOFF, agent_result_payload, handback_prompt, write_agent_transcript

SCRIPT_ENTRY = "/api/hooks/event"


@pytest.fixture
def counted(monkeypatch) -> dict[str, int]:
    """This test's own ingest counters."""
    stats = dict.fromkeys(middleware.hook_ingest_stats, 0)
    monkeypatch.setattr(middleware, "hook_ingest_stats", stats)
    return stats


@pytest.mark.parametrize("order", [(http_hooks.PATH, SCRIPT_ENTRY), (SCRIPT_ENTRY, http_hooks.PATH), None],
                         ids=["posted-first", "script-first", "together"])
async def test_a_tool_call_delivered_both_ways_is_one_event(env, order):  # noqa: F811
    """A session opened before the update keeps its old registration until it restarts."""
    payload = _pre("toolu_both", "mk-both")
    async with await env.client() as client:
        if order is None:
            answers = await asyncio.gather(*(client.post(path, json=payload)
                                             for path in (http_hooks.PATH, SCRIPT_ENTRY)))
        else:
            answers = [await client.post(path, json=payload) for path in order]
        await client.post(http_hooks.PATH, json=_pre("toolu_next", "mk-next"))
    assert [answer.status_code for answer in answers] == [200, 200]
    assert env.handled("mk-both") == 1 and env.handled("mk-next") == 1


async def test_only_the_script_leaves_a_receipt(env):  # noqa: F811
    async with await env.client() as client:
        await client.post(http_hooks.PATH, json=_pre("toolu_posted", "mk-posted"))
        await client.post(SCRIPT_ENTRY, json=_pre("toolu_sent", "mk-sent"))
    assert env.handled("mk-posted") == env.handled("mk-sent") == 1
    receipts = "SELECT COUNT(*) FROM hook_event_receipts WHERE session_id = ?"
    assert env.count(receipts, SESSION) == 1


@pytest.mark.parametrize("body", [b"", b"{", b"[1]", b'"text"', b"{}", b'{"hook_event_name": 3}'],
                         ids=["empty", "broken", "list", "text", "no-event", "event-not-text"])
async def test_a_body_that_is_no_payload_is_counted_and_answered(env, counted, body):  # noqa: F811
    async with await env.client() as client:
        answer = await client.post(http_hooks.PATH, content=body)
    assert (answer.status_code, answer.json(), counted["failed"]) == (200, {}, 1)


async def test_a_failure_stays_out_of_the_session_and_the_other_copy_is_handled(env, counted, monkeypatch):  # noqa: F811
    async with await env.client() as client:
        handle = env.translator.handle_event

        async def broken(_data):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(env.translator, "handle_event", broken)
        answer = await client.post(http_hooks.PATH, json=_pre("toolu_retry", "mk-retry"))
        monkeypatch.setattr(env.translator, "handle_event", handle)
        await client.post(SCRIPT_ENTRY, json=_pre("toolu_retry", "mk-retry"))
    assert (answer.status_code, answer.json(), counted["failed"]) == (200, {}, 1)
    assert env.handled("mk-retry") == 1


async def test_waiting_too_long_for_the_database_stays_out_of_the_session(env, counted, monkeypatch):  # noqa: F811
    """Only the entry Claude Code posts to; the script's client reads the 503 and sends the event again."""
    holding, release = asyncio.Event(), asyncio.Event()
    async with await env.client() as client:
        [queue] = [entry for entry in client._transport.app.user_middleware
                   if entry.cls is middleware.SQLiteConcurrencyMiddleware]
        queue.kwargs.update(max_concurrent=1, queue_timeout=0.05)
        handle = env.translator.handle_event

        async def slow(data):
            holding.set()
            await release.wait()
            return await handle(data)

        monkeypatch.setattr(env.translator, "handle_event", slow)
        busy = asyncio.create_task(client.post(SCRIPT_ENTRY, json=_pre("toolu_slow", "mk-slow")))
        await holding.wait()
        posted = await client.post(http_hooks.PATH, json=_pre("toolu_late", "mk-late"))
        sent = await client.post(SCRIPT_ENTRY, json=_pre("toolu_late", "mk-late"))
        release.set()
        await busy
    assert (posted.status_code, posted.json(), counted["failed"]) == (200, {}, 1)
    assert (sent.status_code, sent.json()) == (503, {"detail": "Server busy, please retry"})
    assert env.handled("mk-slow") == 1 and env.handled("mk-late") == 0


async def test_the_record_outlives_a_failing_followup(env, counted, monkeypatch):  # noqa: F811
    async def broken(*_args):
        raise OSError("transcript gone")

    monkeypatch.setattr(cc_tool_followups, "watermark", broken)
    async with await env.client() as client:
        await client.post(http_hooks.PATH, json=_pre("toolu_f", "mk-f"))
        answer = await client.post(http_hooks.PATH, json=_pre("toolu_f", "mk-f", "PostToolUse"))
    assert (answer.status_code, answer.json(), counted["failed"]) == (200, {}, 1)
    assert env.handled("mk-f") == 1


async def test_a_payload_over_the_script_entrys_limit_is_recorded(env, counted):  # noqa: F811
    """The script cut a payload before sending it; Claude Code sends it whole."""
    payload = _pre("toolu_big", "mk-big") | {"tool_response": {"stdout": "x" * (middleware._MAX_BODY_BYTES + 1)}}
    async with await env.client() as client:
        assert (await client.post(SCRIPT_ENTRY, json=payload)).status_code == 413
        answer = await client.post(http_hooks.PATH, json=payload)
    assert (answer.status_code, answer.json(), counted["failed"]) == (200, {}, 0)
    assert env.handled("mk-big") == 1


@pytest.mark.parametrize("declared", [True, False], ids=["with-length", "chunked"])
async def test_a_payload_over_the_limit_is_dropped_and_counted(env, counted, monkeypatch, declared):  # noqa: F811
    monkeypatch.setattr(middleware, "_MAX_RAW_HOOK_BYTES", 4096)
    body = json.dumps(_pre("toolu_huge", "mk-huge") | {"tool_response": "x" * 8192}).encode("utf-8")

    async def chunks():
        yield body[:3000]
        yield body[3000:]

    async with await env.client() as client:
        answer = await client.post(http_hooks.PATH, content=body if declared else chunks())
    assert (answer.status_code, answer.json()) == (200, {})
    assert (counted["oversized"], counted["failed"]) == (1, 0)
    assert env.handled("mk-huge") == 0


@pytest.mark.parametrize("service, session, setting, spoken", [
    ("en_US", "zh_CN", None, "zh"), ("zh_CN", "en_US", None, "en"),
    ("zh_CN", "", None, "zh"), ("en_US", "en_US", "chinese", "zh"),
])
async def test_the_user_is_spoken_to_in_the_language_of_their_session(
        env, tmp_path, monkeypatch, service, session, setting, spoken):  # noqa: F811
    """What it started in, when neither the Dashboard nor Claude Code's settings say; the service's own last."""
    use_home(monkeypatch, tmp_path)
    monkeypatch.setenv("LC_ALL", f"{service}.UTF-8")
    transcript = tmp_path / ".claude" / "projects" / "-p" / f"{SESSION}.jsonl"
    transcript.parent.mkdir(parents=True)
    (tmp_path / ".aiteam").mkdir()
    if setting:
        (tmp_path / ".claude" / "settings.json").write_text(json.dumps({"language": setting}))
    if session:
        session_facts.save(paths.os_data_dir(), paths.cc_config_dir(), SESSION,
                           session_facts.SessionFacts(language=session))
    write_agent_transcript(transcript, "achild", [("msg_1", HANDOFF + 1_000)])
    payloads = [
        {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "git add .env"}},
        {"hook_event_name": "UserPromptSubmit", "prompt": handback_prompt("achild")},
        agent_result_payload(transcript, "achild", total=HANDOFF + 1_000),
    ]
    async with await env.client() as client:
        answers = [(await client.post(http_hooks.PATH, json={
            **payload, "session_id": SESSION, "transcript_path": str(transcript), "cwd": str(tmp_path)})).json()
            for payload in payloads]
    refusal, prompted, followed = answers
    heard = [refusal["hookSpecificOutput"]["permissionDecisionReason"], prompted["systemMessage"],
             followed["systemMessage"]]
    assert ["zh" if re.search("[\u4e00-\u9fff]", line) else "en" for line in heard] == [spoken] * 3, heard


async def test_no_answer_goes_to_the_disk_on_the_event_loop(env, tmp_path, monkeypatch):  # noqa: F811
    """A slow volume under one session must not hold up the answers of the others."""
    use_home(monkeypatch, tmp_path)
    (tmp_path / ".aiteam").mkdir()
    loop_thread, on_the_loop = threading.get_ident(), set()

    def watch(module, name):
        real = getattr(module, name)

        def call(*args, **kwargs):
            if threading.get_ident() == loop_thread and str(tmp_path) in str(args[:1]):
                ours = [frame for frame in traceback.extract_stack() if "/src/aiteam/" in frame.filename]
                on_the_loop.add((name, *(f"{frame.name}:{frame.lineno}" for frame in ours[-3:])))
            return real(*args, **kwargs)

        monkeypatch.setattr(module, name, call)

    async def recorded(_event):
        """What recording an event reads is not looked at here."""
        return {}

    session = {"session_id": SESSION, "cwd": str(tmp_path / "unregistered"),
               "transcript_path": str(tmp_path / ".claude" / "projects" / "-p" / f"{SESSION}.jsonl")}
    async with await env.client() as client:
        monkeypatch.setattr(env.translator, "handle_event", recorded)
        for module, name in ((os.path, "realpath"), (os, "stat"), (os, "lstat"), (os, "scandir"),
                             (os, "listdir"), (os, "open"), (io, "open"), (builtins, "open")):
            watch(module, name)
        for event, fields in [
            ("PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "git add .env"}}),
            ("PreToolUse", {"tool_name": "Agent", "tool_input": {"prompt": "p"}}),
            ("PostToolUse", {"tool_name": "Bash", "tool_input": {}, "agent_id": "achild"}),
            ("PermissionDenied", {"tool_name": "Bash", "tool_input": {}, "tool_use_id": "toolu_1", "reason": "r"}),
            ("UserPromptSubmit", {"prompt": handback_prompt("achild")}),
            ("SubagentStart", {"agent_id": "achild", "agent_type": "builder"}),
            ("PreCompact", {"trigger": "manual"}), ("PostCompact", {"trigger": "manual"}),
        ]:
            answer = await client.post(http_hooks.PATH, json={**session, "hook_event_name": event, **fields})
            assert answer.status_code == 200
    assert not on_the_loop
