"""Channel notice rendering, delivery, and identity changes through the API."""

from __future__ import annotations

import logging
from datetime import timedelta

import httpx
import pytest
from testlib import UNHURRIED_DETECTOR_S, channel_framing

from aiteam.api import channel_identity_observer
from aiteam.clock import utc_now
from aiteam.services.notices import delivery, ledger

from .world import CC_TOOL, Api, cc_session, codex_thread, slow_inbox_count

CHANNEL = "team:identity"
# A machine this slow runs the inbox count past its production deadline (0.3s), not past this world's.
SLOW_COUNT_S = 1.0
CC_ACK = "mcp__ai-team-os__channel_read_ack"
CODEX_ACK = "mcp__ai_team_os__channel_read_ack"


async def ack(api: Api, reader: str, *, channel: str = CHANNEL, last_read_at: str = "") -> httpx.Response:
    """``reader`` clears the channel up to ``last_read_at`` (its latest message if left out); the route's answer."""
    if not last_read_at:
        latest = (await api.client.get(f"/api/channels/{channel}/messages"))
        last_read_at = max(message["created_at"] for message in latest.json()["data"])
    response = await api.client.post(f"/api/channels/{channel}/read-cursor", json={
        "reader": reader, "project_id": api.project_id, "last_read_at": last_read_at})
    assert response.status_code == 200, response.text
    return response


def ack_result(host: str, answer: httpx.Response) -> object:
    """The route's answer as channel_read_ack hands it to the host's PostToolUse hook."""
    content = [{"type": "text", "text": answer.text}]
    return content if host == "cc" else {"content": content, "structuredContent": answer.json()}


async def codex_session(api: Api, tail: str, **declare) -> str:
    """A Codex root thread with an identity row; ``declare`` it declares through channel_identity."""
    thread = codex_thread(tail)
    if declare:
        await api.declare(thread, codex=True, **declare)
    else:
        await api.codex("PreToolUse", thread, tool_name="mcp__ai_team_os__channel_who", tool_input={},
                        tool_use_id=api.next_call())
    return thread


async def cc_main(api: Api, prefix: str, **declare) -> str:
    session = cc_session(prefix)
    api.register_cc(session)
    if declare:
        await api.declare(session, **declare)
    else:
        await api.touch(session)
    return session


def clear_call(reader: str) -> str:
    return f'reader="{reader}"'


async def mention_notices(api: Api, status: str = "active") -> list[dict]:
    response = await api.client.get("/api/notices", params={"project_id": api.project_id, "status": status})
    assert response.status_code == 200, response.text
    ids = {"channel_mention", "channel_shared_mention"}
    return [row for row in response.json()["items"] if row["catalog_id"] in ids]


@pytest.mark.parametrize(("host", "language", "assistant"), [
    ("cc", "zh", "Claude"), ("codex", "en", "Codex"),
], ids=["cc-zh", "codex-en"])
@pytest.mark.parametrize("shared", [False, True], ids=["own-name", "shared-name"])
async def test_prompt_summarizes_unread_mentions_across_channels(api, host, language, assistant, shared):
    declare = cc_main if host == "cc" else codex_session
    session = await declare(api, "a101", name="pe2-review")
    shared_name = f"leader-{host}"
    recipient = shared_name if shared else "pe2-review"
    for channel, sender in [
        ("team:z", "first"), ("team:a", "second"), ("team:a", "third"), ("team:z", "codex-ai-team-os-627e"),
    ]:
        await api.repo.create_channel_message(channel, sender, "please look", [recipient], project_id=api.project_id)

    response = await api.client.post("/api/notices/pending", json={
        "host": host, "event": "UserPromptSubmit", "session_id": session, "cwd": str(api.root),
        "reader": shared_name, "facts": {"entrypoint": "cli", "fallback_language": language},
    })
    assert response.status_code == 200, response.text
    told = response.json()

    expected = {
        "zh": f"2 个频道有人点名你（共 4 条，最新是 codex-ai-team-os-627e 在 team:z），已交给 {assistant} 处理",
        "en": "You were mentioned in 2 channels (4 total, latest by codex-ai-team-os-627e in team:z), "
              f"passed to {assistant}",
    }
    for channel in ("team:z", "team:a"):
        assert f'channel_read_ack(channel="{channel}", reader="pe2-review"' in told["model_text"]
    assert "last_read_at=<created_at of the last message you read>" in told["model_text"]
    assert told["user_text"] == "[AI Team OS] " + expected[language]
    assert not channel_framing(told["model_text"]), told["model_text"]


async def test_one_sessions_notice_survives_another_sessions_prompt_and_ack(api):
    review = await codex_session(api, "e8b9e1", name="codex-review")
    close = await codex_session(api, "e8b9e2", name="codex-close")
    await api.send(["codex-review"])
    await api.send(["codex-close"])

    model = (await api.prompt(close, "codex", reader="leader-codex"))["model_text"]
    assert clear_call("codex-close") in model and "codex-review" not in model
    await ack(api, "codex-close")
    await api.restart()

    model = (await api.prompt(review, "codex", reader="leader-codex"))["model_text"]
    assert clear_call("codex-review") in model
    [remaining] = await mention_notices(api)
    assert remaining["session_id"] == review


@pytest.mark.parametrize("other_host", ["cc", "codex"])
async def test_old_task_mail_reaches_all_holders_and_clears_for_all(api, other_host):
    task_id = await api.task()
    codex = await codex_session(api, "b200b2", name="worker-for-task", task_id=task_id)
    declare = cc_main if other_host == "cc" else codex_session
    other = await declare(api, "b201b2", name="checker-for-task", task_id=task_id)
    mention = f"task-{task_id[:8]}"
    await api.repo.create_channel_message(CHANNEL, "peer", "old task mail", [mention], project_id=api.project_id)

    worked = await api.prompt(codex, "codex", reader="leader-codex")
    checked = await api.prompt(other, other_host, reader=f"leader-{other_host}")
    assert clear_call("worker-for-task") in worked["model_text"]
    assert clear_call("checker-for-task") in checked["model_text"]
    assert {row["session_id"] for row in await mention_notices(api)} == {codex, other}

    await ack(api, "worker-for-task")
    await api.restart()

    assert await mention_notices(api) == []


async def test_an_uncleared_inbox_is_recalled_every_third_prompt(api):
    session = await codex_session(api, "3e3e01", name="slow-reader")
    await api.send(["slow-reader"])
    told = [await api.prompt(session, "codex", reader="leader-codex") for _ in range(3)]
    assert clear_call("slow-reader") in told[0]["model_text"]
    assert "[channel unread]" not in told[1]["model_text"]
    reminder = told[2]["model_text"]
    assert "[channel unread]" in reminder and "slow-reader" in reminder


async def test_prompt_with_failed_recount_does_not_expose_mail_after_takeover(api, monkeypatch):
    former = await cc_main(api, "f2f201", name="formerly-held")
    await api.send(["formerly-held"])
    await api.prompt(former, reader="leader-cc")
    await api.declare(former, name="new-reader")

    async def kept_open(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(ledger, "release_mentions", kept_open)
    await cc_main(api, "f2f202", name="formerly-held")
    [stale] = await mention_notices(api)
    assert stale["session_id"] == former

    async def unavailable(*_args, **_kwargs):
        raise RuntimeError("the inbox read failed")

    # The delivery can be retried once it is out of flight.
    next_prompt = utc_now() + timedelta(minutes=2)
    monkeypatch.setattr(ledger, "utc_now", lambda: next_prompt)
    with monkeypatch.context() as fault:
        fault.setattr(api.repo, "count_inbox_unread", unavailable)
        prompted = await api.prompt(former, reader="leader-cc")
        assert "channel_read_ack(" not in prompted["model_text"]
        assert [row["key"] for row in await mention_notices(api)] == [stale["key"]]

    prompted = await api.prompt(former, reader="leader-cc")
    assert "channel_read_ack(" not in prompted["model_text"]
    assert await mention_notices(api) == []


async def test_a_count_past_its_deadline_holds_the_mention_for_the_next_prompt(api, monkeypatch):
    """A late count is no data: that prompt says nothing of the mail and registers nothing.

    The mail stays unread, so the next prompt counts it again and gives the notice: one
    prompt late, not lost (docs/user-notice-design.md, E10).
    """
    session = await codex_session(api, "5105e1", name="late-reader")
    await api.send(["late-reader"])
    with monkeypatch.context() as late:
        slow_inbox_count(late, UNHURRIED_DETECTOR_S + 1)  # past any deadline, the production one included
        held = await api.prompt(session, "codex", reader="leader-codex")
    assert clear_call("late-reader") not in held["model_text"]
    assert await mention_notices(api) == []

    given = await api.prompt(session, "codex", reader="leader-codex")
    assert clear_call("late-reader") in given["model_text"]
    await api.restart()
    assert [row["session_id"] for row in await mention_notices(api)] == [session]


async def test_a_busy_machine_changes_no_answer_in_this_world(api, monkeypatch):
    """The world lifts the detector deadlines, so a count slower than the production one still lands.

    The prompt carries the mention and the ack's recount closes it, as on an idle machine.
    """
    slow_inbox_count(monkeypatch, SLOW_COUNT_S)
    session = await codex_session(api, "b05e01", name="busy-reader")
    await api.send(["busy-reader"])

    assert clear_call("busy-reader") in (await api.prompt(session, "codex", reader="leader-codex"))["model_text"]
    await ack(api, "busy-reader")
    await api.restart()
    assert await mention_notices(api) == []


async def test_taking_an_absent_sessions_current_name_closes_its_old_notice(api):
    holder = cc_session("e100")
    registry = api.register_cc(holder)
    await api.declare(holder, name="zz-moved")
    await api.send(["zz-moved"])
    assert clear_call("zz-moved") in (await api.prompt(holder))["model_text"]
    registry.unlink()

    await cc_main(api, "e101", name="zz-moved")

    await api.restart()
    assert await mention_notices(api) == []


async def test_a_call_that_only_asks_for_its_names_leaves_the_notices_alone(api, monkeypatch):
    calls = []
    real = ledger.release_mentions

    async def spy(*args, **kwargs):
        calls.append(kwargs)
        await real(*args, **kwargs)

    monkeypatch.setattr(ledger, "release_mentions", spy)
    session = await cc_main(api, "e200")

    await api.declare(session)
    assert calls == []
    await api.declare(session, name="zz-asked")
    assert len(calls) == 1


@pytest.mark.parametrize("retry", ["same-receipt", "new-call"])
async def test_declaration_retries_a_failed_notice_refresh(api, monkeypatch, caplog, retry):
    caplog.set_level(logging.INFO, logger=channel_identity_observer.__name__)
    real = ledger.release_mentions
    failures = [RuntimeError("the ledger is locked")]

    async def fails_once(*args, **kwargs):
        if failures:
            raise failures.pop()
        await real(*args, **kwargs)

    holder = cc_session("e300")
    registry = api.register_cc(holder)
    await api.declare(holder, name="zz-left")
    await api.send(["zz-left"])
    assert clear_call("zz-left") in (await api.prompt(holder))["model_text"]
    registry.unlink()
    declarer = await cc_main(api, "e301")
    monkeypatch.setattr(ledger, "release_mentions", fails_once)

    call = await api.declare(declarer, name="zz-left")
    [stale] = await mention_notices(api)
    assert stale["session_id"] == holder
    assert any(record.levelno == logging.WARNING and record.exc_info for record in caplog.records
               if record.name == channel_identity_observer.__name__)
    if retry == "same-receipt":
        repeated = await api.cc("PostToolUse", declarer, tool_name=CC_TOOL, tool_use_id=call,
                                tool_input={"name": "zz-left"}, tool_response=[{"type": "text", "text": "{}"}])
        assert repeated["duplicate"] is True
        assert [outcome.call_id for outcome in await api.declarations(declarer)] == [call]
        assert [row["session_id"] for row in await mention_notices(api)] == [holder]
        prompt = await api.prompt(holder, reader="leader-cc")
        assert "channel_read_ack(" not in prompt["model_text"]
    else:
        await api.declare(declarer, name="zz-left")

    await api.restart()
    assert await mention_notices(api) == []


async def test_old_shared_mail_held_back_by_the_line_budget_still_reaches_the_model(api):
    named = await codex_session(api, "c3c301", name="pe2-review")
    for _ in range(delivery.CONTEXT_TOTAL + 1):
        await api.send(["pe2-review"])
        shown = (await api.prompt(named, "codex", reader="leader-codex"))["user_text"]
        await ack(api, "pe2-review")
        if not shown:
            break
    else:
        pytest.fail("the context never ran out of lines")
    await api.repo.create_channel_message(
        CHANNEL, "peer", "old shared mail", ["leader-codex"], project_id=api.project_id,
    )

    held = await api.prompt(named, "codex", reader="leader-codex")

    assert held["user_text"] == ""
    model = held["model_text"]
    assert "did not show the user" in model
    assert "old shared mail" in model and clear_call("pe2-review") in model


def proxy_records(caplog) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.name == channel_identity_observer.__name__
            and "channel.proxy_ack_observed" in record.getMessage()]


@pytest.mark.parametrize("host", ["cc", "codex"])
async def test_a_sub_agent_clearing_its_sessions_name_is_recorded_not_stopped(api, caplog, host):
    """Recorded from the call's receipt: a call that left project_id out cleared the tool's own project."""
    caplog.set_level(logging.INFO, logger=channel_identity_observer.__name__)
    session = await cc_main(api, "d100") if host == "cc" else await codex_session(api, "d100d1")
    base = (await api.identity(session)).base_name
    await api.send([base])
    receipt = ack_result(host, await ack(api, base))
    arguments = {"channel": CHANNEL, "reader": base, "last_read_at": "<the latest message>"}
    call = {"tool_input": arguments, "tool_response": receipt}

    if host == "cc":
        await api.cc("PostToolUse", session, agent_id="sub-1", agent_type="general-purpose", tool_name=CC_ACK,
                     tool_use_id=api.next_call(), **call)
        await api.cc("PostToolUse", session, tool_name=CC_ACK, tool_use_id=api.next_call(), **call)
    else:
        await api.codex("PostToolUse", session, child="019b0000-0000-7000-8000-00000000d100", tool_name=CODEX_ACK,
                        tool_use_id=api.next_call(), **call)
        await api.codex("PostToolUse", session, tool_name=CODEX_ACK, tool_use_id=api.next_call(), **call)

    [record] = proxy_records(caplog)
    message = record.getMessage()
    assert record.levelno == logging.WARNING  # the API log keeps warnings: uvicorn configures no app logger
    assert f"reader={base}" in message and "kind=name" in message and f"project={api.project_id}" in message
    assert f"holder={session}" in message and ("agent=sub-1" in message if host == "cc" else "agent=019b" in message)


@pytest.mark.parametrize(("reader", "recorded"), [("leader-codex", "kind=shared"), ("nobody-holds-it", None)])
async def test_a_codex_child_clearing_a_shared_name_is_recorded_and_an_unheld_name_is_not(
        api, caplog, reader, recorded):
    caplog.set_level(logging.INFO, logger=channel_identity_observer.__name__)
    thread = await codex_session(api, "d200d2")
    arguments = {"channel": CHANNEL, "reader": reader, "last_read_at": "2026-12-11T00:00:00Z"}
    receipt = ack_result("codex", await ack(api, reader, last_read_at=arguments["last_read_at"]))

    await api.codex("PostToolUse", thread, child="019b0000-0000-7000-8000-00000000c0de", tool_name=CODEX_ACK,
                    tool_input=arguments, tool_use_id=api.next_call(), tool_response=receipt)

    records = proxy_records(caplog)
    assert [recorded in record.getMessage() for record in records] == ([True] if recorded else [])

