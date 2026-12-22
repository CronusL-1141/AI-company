"""POST /api/hooks/cc: what Claude Code gets back when something is wrong, and one row for two deliveries.

The rows and answers of every event are compared with the forwarding script's in
tests/integration/test_cc_hook_entries.py.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from aiteam.api import cc_tool_followups, middleware
from aiteam.hooks import http_hooks
from tests.unit.api.test_hook_receipts import SESSION, _pre, env  # noqa: F401 - the fixture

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
