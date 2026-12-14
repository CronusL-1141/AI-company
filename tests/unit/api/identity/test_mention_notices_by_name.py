"""Mention notices by name (wake design §4.6, §14 A; task e8b9ebab): who is told of which mention.

A session is told of the mentions of each of its names (base name, declared name,
task) with a clear call for that name, and nobody else is: a name it gave up no
longer brings it anything, even from a notice still open. Mentions of its host's
shared name reach it in full, as before, while it declared nothing; once it declared
a name or a task they are only counted, without a clear call. One ack rechecks every
session's notice of the acked name, on both hosts.

The world (real app, hosts' payloads, restarts) is tests/unit/api/identity/world.py;
notice rows are read back from the database file after a restart.
"""

from __future__ import annotations

import logging
import sqlite3

import httpx
import pytest
from testlib import channel_framing

from aiteam.api import channel_identity_observer
from aiteam.services.notices import delivery, ledger

from .world import Api, cc_session, codex_thread

CHANNEL = "team:identity"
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


def mention_rows(api: Api, status: str = "active") -> list[tuple[str, str, str, str]]:
    """(catalog id, key, session id, host) of the mention notices with ``status``, read from the file."""
    with sqlite3.connect(api.db_path) as connection:
        return sorted(connection.execute(
            "SELECT catalog_id, key, session_id, host FROM notices "
            "WHERE catalog_id IN ('channel_mention', 'channel_shared_mention') AND status = ?", (status,)))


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


@pytest.mark.parametrize(("host", "language", "assistant"), [
    ("cc", "zh", "Claude"), ("codex", "en", "Codex"),
], ids=["cc-zh", "codex-en"])
@pytest.mark.parametrize("shared", [False, True], ids=["own-name", "shared-name"])
async def test_prompt_summarizes_unread_mentions_across_channels(api, monkeypatch, host, language, assistant, shared):
    # Given a named session and two unread mentions in each of two channels, with
    # the latest mention back in the channel that got the first message.
    from aiteam.api.routes import channels

    monkeypatch.setattr(channels, "wake_on_message", lambda *_: None)
    if host == "cc":
        session = await cc_main(api, "a101", name="pe2-review")
    else:
        session = await codex_session(api, "a101", name="pe2-review")
    shared_name = f"leader-{host}"
    recipient = shared_name if shared else "pe2-review"
    for channel, sender in [
        ("team:z", "first"), ("team:a", "second"), ("team:a", "third"), ("team:z", "codex-ai-team-os-627e"),
    ]:
        sent = await api.client.post(f"/api/channels/{channel}/messages", json={
            "sender": sender, "content": "please look", "mentions": [recipient], "project_id": api.project_id,
        })
        assert sent.status_code == 201, sent.text

    # When the session's prompt asks for its notices in the host language.
    response = await api.client.post("/api/notices/pending", json={
        "host": host, "event": "UserPromptSubmit", "session_id": session, "cwd": str(api.root),
        "reader": shared_name, "facts": {"entrypoint": "cli", "fallback_language": language},
    })
    assert response.status_code == 200, response.text
    told = response.json()

    # Then the first line accounts for every unread channel, and uses the latest
    # sender and channel together. The shared-name line gives counts only.
    if shared:
        expected = {
            "zh": f"共享名 {shared_name} 在 2 个频道有点名未读（共 4 条，最新在 team:z），不一定是给本会话的",
            "en": f"Shared name {shared_name} has 4 unread in 2 channels (latest in team:z), "
                  "may be for another session",
        }
        assert "codex-ai-team-os-627e" not in told["model_text"]
        assert "channel_read_ack(" not in told["model_text"]
        assert 'channel="team:a" count=2' in told["model_text"]
        assert 'channel="team:z" count=2' in told["model_text"]
    else:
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


# ================================================================ own names


async def test_each_name_of_a_session_brings_its_own_notice_with_its_clear_call(api):
    task_id = await api.task()
    session = await cc_main(api, "a100", name="pe2-review", task_id=task_id)
    names = [(await api.identity(session)).base_name, "pe2-review", f"task-{task_id[:8]}"]
    for name in names:
        assert (await api.send([name], channel=f"team:{name}")).status_code == 201

    told = (await api.prompt(session, reader="leader-cc"))["model_text"]

    assert all(clear_call(name) in told for name in names), told
    assert not channel_framing(told), told
    await api.restart()
    rows = mention_rows(api)
    assert {key.split(":")[1] for _, key, _, _ in rows} == set(names)
    assert all(catalog == "channel_mention" and owner == session and host == "cc"
               and key.startswith(f"channel_mention:{key.split(':')[1]}:{api.project_id}:{session}:")
               for catalog, key, owner, host in rows)


async def test_e8b9ebab_a_mention_of_one_sessions_name_survives_another_sessions_prompt_and_ack(api):
    """Two Codex sessions with their own names: B prompts and clears its own; A is still told."""
    review = await codex_session(api, "e8b9e1", name="codex-review")
    clo = await codex_session(api, "e8b9e2", name="codex-clo")
    await api.send(["codex-review"])
    await api.send(["codex-clo"])

    clo_told = (await api.prompt(clo, "codex", reader="leader-codex"))["model_text"]
    assert clear_call("codex-clo") in clo_told and "codex-review" not in clo_told
    await ack(api, "codex-clo")
    await api.restart()

    review_told = (await api.prompt(review, "codex", reader="leader-codex"))["model_text"]
    assert clear_call("codex-review") in review_told
    assert [key.split(":")[1] for _, key, _, _ in mention_rows(api, "cleared")] == ["codex-clo"]


async def test_two_sessions_declaring_one_task_on_one_host_are_both_told(api):
    task_id = await api.task()
    builder = await codex_session(api, "7a5101", task_id=task_id)
    reviewer = await codex_session(api, "7a5102", task_id=task_id)
    mention = f"task-{task_id[:8]}"
    await api.send([mention])

    assert clear_call(mention) in (await api.prompt(builder, "codex", reader="leader-codex"))["model_text"]
    assert clear_call(mention) in (await api.prompt(reviewer, "codex", reader="leader-codex"))["model_text"]


async def test_a_task_declared_on_both_hosts_is_cleared_on_both_by_one_ack(api):
    """The recheck after an ack no longer assumes one reader belongs to one host."""
    task_id = await api.task()
    cc = await cc_main(api, "b200", task_id=task_id)
    codex = await codex_session(api, "b200b2", task_id=task_id)
    mention = f"task-{task_id[:8]}"
    await api.send([mention])
    assert clear_call(mention) in (await api.prompt(cc, reader="leader-cc"))["model_text"]
    assert clear_call(mention) in (await api.prompt(codex, "codex", reader="leader-codex"))["model_text"]
    assert {host for _, _, _, host in mention_rows(api)} == {"cc", "codex"}

    await ack(api, mention)
    await api.restart()

    assert mention_rows(api) == []
    assert {(owner, host) for _, _, owner, host in mention_rows(api, "cleared")} == {(cc, "cc"), (codex, "codex")}


async def test_an_uncleared_mention_of_an_own_name_is_recalled_every_third_prompt(api):
    session = await codex_session(api, "3e3e01", name="slow-reader")
    await api.send(["slow-reader"])
    told = [await api.prompt(session, "codex", reader="leader-codex") for _ in range(3)]
    assert clear_call("slow-reader") in told[0]["model_text"]
    assert "[channel unread]" not in told[1]["model_text"]
    reminder = told[2]["model_text"]
    assert "[channel unread]" in reminder and "slow-reader" in reminder


# ================================================================ names that change hands


async def _old_name_held_back(api: Api, tail: str) -> tuple[str, str]:
    """A Codex session holding "zz-old" whose notice of it is still waiting when it gives the name up.

    Codex shows one line per prompt: of two mention notices found together, the base
    name's ("codex-...") sorts first, so the line goes to it and zz-old's waits.
    """
    old = await codex_session(api, tail, name="zz-old")
    base = (await api.identity(old)).base_name
    await api.send([base])
    await api.send(["zz-old"])
    first = await api.prompt(old, "codex", reader="leader-codex")
    assert base in first["user_text"] or clear_call(base) in first["model_text"], first
    await api.declare(old, codex=True, name="zz-new")
    return old, base


async def test_a_name_given_up_closes_its_notice_and_goes_to_its_new_holder_only(api):
    """A name's mention notices go only to the session holding the name when they are given."""
    old, _ = await _old_name_held_back(api, "f1f101")
    newer = await codex_session(api, "f1f102", name="zz-old")  # free now: taken, not transferred

    assert clear_call("zz-old") not in (await api.prompt(old, "codex", reader="leader-codex"))["model_text"]
    assert clear_call("zz-old") in (await api.prompt(newer, "codex", reader="leader-codex"))["model_text"]
    await api.restart()
    owners = {owner: status for status in ("active", "cleared") for _, key, owner, _ in mention_rows(api, status)
              if key.split(":")[1] == "zz-old"}
    assert owners == {old: "cleared", newer: "active"}


async def test_the_former_holder_is_not_offered_the_name_while_its_notice_is_still_open(api, monkeypatch):
    """Delivery itself checks the names held now; closing the notice at the declaration is only tidying."""
    async def kept_open(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(ledger, "release_mentions", kept_open)
    old, _ = await _old_name_held_back(api, "f2f201")

    assert clear_call("zz-old") not in (await api.prompt(old, "codex", reader="leader-codex"))["model_text"]
    assert [owner for _, key, owner, _ in mention_rows(api) if key.split(":")[1] == "zz-old"] == [old]


async def test_a_name_passed_on_from_a_session_that_is_gone_closes_the_former_holders_notice(api):
    holder = cc_session("e100")
    registry = api.register_cc(holder)
    await api.declare(holder, name="zz-moved")
    await api.send(["zz-moved"])
    assert clear_call("zz-moved") in (await api.prompt(holder))["model_text"]
    registry.unlink()  # the holder's session ended

    await cc_main(api, "e101", name="zz-moved")

    await api.restart()
    assert [(owner, status) for status in ("active", "cleared") for _, key, owner, _ in mention_rows(api, status)
            if key.split(":")[1] == "zz-moved"] == [(holder, "cleared")]


def _zz_rows(api: Api, name: str) -> list[tuple[str, str]]:
    return [(owner, status) for status in ("active", "cleared") for _, key, owner, _ in mention_rows(api, status)
            if key.split(":")[1] == name]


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


@pytest.mark.parametrize("change", ["given-up", "passed-on"])
async def test_a_release_that_failed_is_done_when_the_same_declaration_comes_again(api, monkeypatch, caplog, change):
    """The identity change stands either way; the next identical call closes what the failed one left open."""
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
    monkeypatch.setattr(ledger, "release_mentions", fails_once)
    if change == "given-up":
        declarer, arguments = holder, {"name": "zz-other"}
    else:
        registry.unlink()  # the holder's session ended; the name passes on
        declarer, arguments = await cc_main(api, "e301"), {"name": "zz-left"}

    await api.declare(declarer, **arguments)
    assert _zz_rows(api, "zz-left") == [(holder, "active")]
    assert any(record.levelno == logging.WARNING and record.exc_info for record in caplog.records
               if record.name == channel_identity_observer.__name__)
    await api.declare(declarer, **arguments)

    await api.restart()
    assert _zz_rows(api, "zz-left") == [(holder, "cleared")]


# ================================================================ shared names (§14 A)


@pytest.mark.parametrize("registered", [True, False], ids=["base-name-only", "no-identity-row"])
async def test_shared_name_mentions_reach_a_session_that_declared_nothing_as_before(api, registered):
    """e8b9ebab: messages mentioning only leader-codex behave as they always did for such a session."""
    thread = await codex_session(api, "0a0a01") if registered else codex_thread("0a0a02")
    await api.send(["leader-codex"])

    given = await api.prompt(thread, "codex", reader="leader-codex")

    assert clear_call("leader-codex") in given["model_text"] and "identity" in given["user_text"]
    await api.restart()
    [(catalog, key, owner, host)] = mention_rows(api)
    # The key it always had: one notice for the host, no session bound to it.
    assert (catalog, owner, host) == ("channel_mention", "", "codex")
    assert key.startswith(f"channel_mention:leader-codex:{api.project_id}:2")


@pytest.mark.parametrize("declared", ["name", "task"])
async def test_a_session_that_declared_a_name_or_task_only_sees_shared_name_mentions_counted(api, declared):
    task_id = await api.task()
    arguments = {"name": "pe2-review"} if declared == "name" else {"task_id": task_id}
    named = await codex_session(api, "c0c001", **arguments)
    plain = await codex_session(api, "c0c002")
    await api.send(["leader-codex"])
    await api.send(["leader-codex"], channel="team:other")

    counted = await api.prompt(named, "codex", reader="leader-codex")
    assert "leader-codex" in counted["user_text"] and "2" in counted["user_text"]
    assert "channel_read_ack(" not in counted["model_text"]
    assert 'channel="team:identity" count=1' in counted["model_text"]
    assert not channel_framing(counted["model_text"]), counted["model_text"]
    # The counted line used nothing up: the session that declared nothing still gets the shared notice.
    assert clear_call("leader-codex") in (await api.prompt(plain, "codex", reader="leader-codex"))["model_text"]
    # A newer mention whose full notice is open and not given yet (Codex shows one line a prompt and
    # the plain session's own name came first): still only counted for the named session.
    plain_base = (await api.identity(plain)).base_name
    await api.send([plain_base])
    await api.send(["leader-codex"])
    assert "1 more pending" in (await api.prompt(plain, "codex", reader="leader-codex"))["user_text"]
    assert "channel_read_ack(" not in (await api.prompt(named, "codex", reader="leader-codex"))["model_text"]
    await ack(api, plain_base)

    await api.restart()
    assert [(catalog, owner) for catalog, _, owner, _ in mention_rows(api)] == [
        ("channel_mention", ""), ("channel_shared_mention", named)]


async def test_a_counted_shared_name_held_back_by_the_line_budget_still_reaches_the_model(api):
    """The user line waits for the budget; the model gets the count at once, still without a clear call."""
    named = await codex_session(api, "c3c301", name="pe2-review")
    base = (await api.identity(named)).base_name
    for _ in range(delivery.CONTEXT_TOTAL + 1):  # spend this context's lines on mentions of its own name
        await api.send([base])
        shown = (await api.prompt(named, "codex", reader="leader-codex"))["user_text"]
        await ack(api, base)
        if not shown:
            break
    else:
        pytest.fail("the context never ran out of lines")
    await api.send(["leader-codex"])

    held = await api.prompt(named, "codex", reader="leader-codex")

    assert held["user_text"] == ""
    note = held["model_text"]
    assert "did not show the user" in note and "shared name leader-codex" in note
    assert 'channel="team:identity" count=1' in note and "channel_read_ack(" not in note


async def test_clearing_the_shared_name_clears_the_counted_lines_too(api):
    named = await codex_session(api, "c1c101", name="pe2-review")
    plain = await codex_session(api, "c1c102")
    await api.send(["leader-codex"])
    await api.prompt(named, "codex", reader="leader-codex")
    await api.prompt(plain, "codex", reader="leader-codex")

    await ack(api, "leader-codex")
    await api.restart()

    assert mention_rows(api) == []
    assert {catalog for catalog, _, _, _ in mention_rows(api, "cleared")} == {
        "channel_mention", "channel_shared_mention"}


async def test_a_session_that_clears_its_declarations_gets_shared_name_mentions_in_full_again(api):
    session = await codex_session(api, "c2c201", name="pe2-review")
    await api.send(["leader-codex"])
    assert "channel_read_ack(" not in (await api.prompt(session, "codex", reader="leader-codex"))["model_text"]

    await api.declare(session, codex=True, name="")
    await api.send(["leader-codex"])

    assert clear_call("leader-codex") in (await api.prompt(session, "codex", reader="leader-codex"))["model_text"]


# ================================================================ acks by a sub-agent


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

