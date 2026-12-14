"""Single-name channel acceptance over an isolated API and HTTP MCP (design §8 A)."""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import httpx
import pytest

from aiteam.clock import parse_utc, utc_now

from .runtime import CC_TOOL, ChannelOS

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")

CHANNEL = "team:single-name"


@pytest.fixture
async def system(tmp_path, request):
    async with httpx.AsyncClient(trust_env=False, timeout=45) as rest:
        runtime = ChannelOS(tmp_path, rest)
        try:
            await runtime.setup(center=getattr(request, "param", "") == "center")
            yield runtime
        finally:
            runtime.close()


async def send(rpc, *names, message="acceptance message"):
    return await rpc.call("channel_send", channel=CHANNEL, sender="acceptance-peer",
                          mentions=list(names), message=message)


def rejected(answer, mention, reason):
    assert answer["success"] is False, answer
    (issue,) = answer["rejected"]
    assert (issue["mention"], issue["reason"]) == (mention, reason), issue
    return issue["explain"]


def data(answer):
    assert answer["success"] is True, answer
    return answer["data"]


async def saved(rpc, name, message="acceptance message"):
    return data(await send(rpc, name, message=message))


async def unread(rpc, reader):
    response = data(await rpc.call("channel_unread", reader=reader))
    assert response["truncated"] is False
    return response["total"]


async def session_unread(system, session):
    response = await system.request(
        "GET", "/api/channels/unread", headers=session.headers, params={"project_id": system.project_id},
    )
    return data(response)["total"]


async def ack(rpc, reader, last):
    data(await rpc.call("channel_read_ack", channel=CHANNEL, reader=reader, last_read_at=last["created_at"]))


async def session_ack(system, session, last):
    data(await system.request("POST", f"/api/channels/{CHANNEL}/read-cursor", {
        "project_id": system.project_id, "last_read_at": last["created_at"],
    }, headers=session.headers))


def message_ids(system):
    return {row[0] for row in system.rows("SELECT id FROM channel_messages")}


def cursors(system):
    return {reader: parse_utc(stamp) for reader, stamp in system.rows(
        "SELECT reader, last_read_at FROM channel_read_cursors WHERE project_id = ? AND channel = ?",
        (system.project_id, CHANNEL),
    )}


async def tasks(system, count):
    return [data(await system.request("POST", f"/api/projects/{system.project_id}/tasks",
                                     {"title": f"Acceptance task {index}"}))["id"]
            for index in range(count)]


async def seed_three_names(system, peer):
    recipient = await system.session()
    default = (await recipient.roster())["base_name"]
    await saved(peer, default, "default delivery")
    await recipient.declare(peer, name="first-name")
    await saved(peer, "first-name", "old-name delivery")
    await recipient.declare(peer, name="last-name")
    last = await saved(peer, "last-name", "current-name delivery")
    return recipient, default, last


async def test_a01_renamed_default_is_rejected_without_a_write(system):
    # Given a session changes its name
    recipient = await system.session()
    default = (await recipient.roster())["base_name"]
    async with system.mcp() as peer:
        await recipient.declare(peer, name="build-owner")
        assert "build-owner" in (await recipient.prompt())["model_text"]
        before = message_ids(system)
        # When a peer sends to its default name
        answer = await send(peer, default)
    # Then the peer sees the replacement and SQLite gains no message
    assert "build-owner" in rejected(answer, default, "renamed")
    assert message_ids(system) == before


async def test_a02_invalid_recipient_rejects_entire_message(system):
    # Given one existing and one unknown name
    recipient = await system.session()
    default = (await recipient.roster())["base_name"]
    before = message_ids(system)
    async with system.mcp() as peer:
        # When the same message mentions both
        answer = await send(peer, default, "nonexistent-recipient")
        rejected(answer, "nonexistent-recipient", "unknown_name")
        # Then neither name receives it
        assert await unread(peer, default) == 0
        assert await unread(peer, "nonexistent-recipient") == 0
    assert message_ids(system) == before


async def test_a03_one_ack_across_names_survives_api_restart(system):
    # Given two mentions under the default name and one under the new name
    recipient = await system.session()
    default = (await recipient.roster())["base_name"]
    async with system.mcp() as peer:
        await saved(peer, default, "default first")
        await saved(peer, default, "default second")
        await recipient.declare(peer, name="review-owner")
        last = await saved(peer, "review-owner", "renamed third")
        before = await unread(peer, "review-owner")
        # When the session acknowledges once and the API process is killed and restarted
        await ack(peer, "review-owner", last)
    await system.restart()
    # Then unread stays zero and both names have persisted cursors
    async with system.mcp() as peer:
        after = await unread(peer, "review-owner")
    assert (before, after, cursors(system)) == (
        3, 0, dict.fromkeys((default, "review-owner"), parse_utc(last["created_at"])),
    )


async def test_a04_takeover_after_host_process_exits_keeps_its_cursor(system):
    # Given a live owner acknowledged the first of three mentions
    former = await system.session()
    successor = await system.session()
    default = (await former.roster())["base_name"]
    name = "handoff-owner"
    async with system.mcp() as peer:
        await former.declare(peer, name=name)
        first = await saved(peer, name, "already read")
        await saved(peer, name, "unread first")
        await saved(peer, name, "unread second")
        await ack(peer, name, first)
        assert await unread(peer, name) == 2
        # When its host process is killed and a second session claims the name
        assert (await former.roster())["presence"] == "present"
        former.kill()
        assert (await former.roster())["presence"] == "absent"
        await successor.declare(peer, name=name)
        assert (await successor.roster())["name"] == name
        # Then only the new owner sees the other two, and the old owner is told on resume
        assert await session_unread(system, successor) == 2
        await former.open(source="resume")
        assert (await former.roster())["name"] == default
        assert await session_unread(system, former) == 0
        outcome = (await former.prompt())["model_text"]
        assert "接手" in outcome and name in outcome and default in outcome, outcome
    assert cursors(system) == {name: parse_utc(first["created_at"])}


async def test_a05_old_name_transfers_while_previous_owner_is_present(system):
    # Given a live owner changes names and leaves one mention under the earlier name
    former = await system.session()
    successor = await system.session()
    async with system.mcp() as peer:
        await former.declare(peer, name="old-owner")
        message = await saved(peer, "old-owner")
        await former.declare(peer, name="new-owner")
        assert await unread(peer, "new-owner") == 1
        # When a second session claims the earlier name
        assert (await former.roster())["presence"] == "present"
        await successor.declare(peer, name="old-owner")
        # Then the mention moves to the second session without waiting for the first to exit
        assert (await former.roster())["presence"] == "present"
        assert (await successor.roster())["name"] == "old-owner"
        assert await session_unread(system, former) == 0
        assert await session_unread(system, successor) == 1
        outcome = (await successor.prompt())["model_text"]
        assert "接手" in outcome and "old-owner" in outcome and "1 条" in outcome, outcome
        former.kill()
        assert await session_unread(system, successor) == 1
    assert message_ids(system) == {message["id"]}


async def test_a08_concurrent_send_and_rename_leave_no_orphaned_messages(system):
    # Given a live session with two candidate names
    recipient = await system.session()
    names = ("race-a", "race-b")
    async with system.mcp() as owner, system.mcp() as peer:
        await recipient.declare(owner, name=names[0])
        seed = await saved(peer, names[0])
        attempts = [(names[index % 2], f"parallel #{index}") for index in range(48)]
        start = asyncio.Event()

        async def rename():
            await start.wait()
            for index in range(16):
                data(await recipient.declare(owner, name=names[(index + 1) % 2]))

        async def send_one(name, message):
            await start.wait()
            return await send(peer, name, message=message)

        # When it repeatedly changes names while peers concurrently send to both
        async with asyncio.TaskGroup() as group:
            group.create_task(rename())
            concurrent = [group.create_task(send_one(*attempt)) for attempt in attempts]
            start.set()
        # Then every stored message appears in a session's unread inbox
        accepted = {seed["id"]}
        for (name, _), result in zip(attempts, concurrent, strict=True):
            answer = result.result()
            if answer["success"]:
                accepted.add(answer["data"]["id"])
            else:
                (issue,) = answer["rejected"]
                assert issue["mention"] == name and issue["reason"] in {"renamed", "unknown_name"}, answer
        assert len(accepted) > 1
        assert accepted == message_ids(system)
        assert await unread(peer, names[0]) == len(accepted)
        assert (await recipient.roster())["name"] == names[0]
        assert {entry["id"] for entry in data(await peer.call("channel_read", channel=CHANNEL))} == accepted


async def test_a09_multiple_tasks_survive_restart_and_a_late_add_cannot_undo_removal(system):
    # Given a session adds three tasks
    recipient = await system.session()
    task_ids = await tasks(system, 22)
    name = "triage-owner"
    async with system.mcp() as peer:
        checked = data(await recipient.declare(peer, name=name, add_tasks=task_ids[:3], project_id=system.project_id))
        assert checked["verdict"] == "pending" and checked["name"]["valid"] and checked["task"]["valid"], checked
    initial = await recipient.roster()
    assert initial["name"] == name and {task["id"] for task in initial["tasks"]} == set(task_ids[:3]), initial
    # When the API restarts, one task is removed, an earlier add arrives, and the limit is reached
    await system.restart()
    async with system.mcp() as peer:
        for task_id in task_ids[:3]:
            items = data(await peer.call("channel_who", task_id=task_id))["items"]
            assert [item["name"] for item in items] == [name]
            assert {task["id"] for task in items[0]["tasks"]} == set(task_ids[:3])
        earlier = utc_now().isoformat()
        await recipient.declare(peer, drop_tasks=[task_ids[0]])
        await recipient.event("PostToolUse", tool_name=CC_TOOL, tool_input={"add_tasks": [task_ids[0]]},
                              tool_use_id=uuid4().hex, tool_response=[],
                              _hook_replay={"origin_at": earlier, "attempt": 2})
        assert data(await peer.call("channel_who", task_id=task_ids[0]))["items"] == []
        await recipient.declare(peer, add_tasks=task_ids[3:21])
        await recipient.declare(peer, add_tasks=[task_ids[21]])
        # Then filters preserve the active tasks, removal holds, and the twenty-first task is refused
        outcome = (await recipient.prompt())["model_text"]
        assert "最多负责 20 个任务" in outcome and "先撤" in outcome, outcome
        roster = data(await peer.call("channel_who", task_id=task_ids[1]))["items"]
        assert len(roster) == 1
        assert {task["id"] for task in roster[0]["tasks"]} == set(task_ids[1:21])
        assert data(await peer.call("channel_who", task_id=task_ids[21]))["items"] == []


async def test_a10_task_mentions_explain_how_to_contact_owner_or_leave_memo(system):
    # Given one owned and one unowned task
    recipient = await system.session()
    owned_id, unowned_id = await tasks(system, 2)
    before = message_ids(system)
    reviewer = "triage-reviewer"
    async with system.mcp() as peer:
        checked = data(await recipient.declare(peer, name=reviewer, add_tasks=[owned_id], project_id=system.project_id))
        assert checked["verdict"] == "pending" and checked["name"]["valid"] and checked["task"]["valid"], checked
        initial = await recipient.roster()
        assert initial["name"] == reviewer and [task["id"] for task in initial["tasks"]] == [owned_id], initial
        # When a peer mentions each task
        owned_name, unowned_name = f"task-{owned_id[:8]}", f"task-{unowned_id[:8]}"
        owned = rejected(await send(peer, owned_name), owned_name, "task_not_addressable")
        unowned = rejected(await send(peer, unowned_name), unowned_name, "task_not_addressable")
    # Then the refusal gives the right next action and neither message is stored
    assert reviewer in owned and reviewer not in unowned
    assert f'task_memo_add(task_id="{owned_id[:8]}")' in owned
    assert f'task_memo_add(task_id="{unowned_id[:8]}")' in unowned
    assert message_ids(system) == before


@pytest.mark.parametrize("system", ["center"], indirect=True)
async def test_a13_sync_node_accepts_unverified_names_and_rejects_retired_addresses(system):
    # Given the API runs in sync-node mode
    status = await system.request("GET", "/api/sync/status")
    assert status["role"] == "center" and status["healthy"], status
    (task_id,) = await tasks(system, 1)
    # When a peer sends to an unknown name, a task, and a shared name
    async with system.mcp() as peer:
        answer = await send(peer, "remote-session")
        task = f"task-{task_id[:8]}"
        rejected(await send(peer, task), task, "task_not_addressable")
        rejected(await send(peer, "leader-cc"), "leader-cc", "shared_name_retired")
    # Then only the unknown name is persisted with an unverified receipt
    accepted = data(answer)
    (receipt,) = answer["unheld"]
    assert (receipt["mention"], receipt["status"]) == ("remote-session", "unverified")
    assert message_ids(system) == {accepted["id"]}


async def test_a14_prompt_groups_three_names_into_one_unread_notice(system):
    # Given a session has one unread mention under each of three names
    async with system.mcp() as peer:
        recipient, _, last = await seed_three_names(system, peer)
    # When it next opens its mouth and later acknowledges the channel once
    prompted = await recipient.prompt()
    # Then one notice shows three unread, and the next prompt is clear
    lines = [line for line in prompted["user_text"].splitlines() if "点名你" in line]
    assert len(lines) == 1 and "3 条新消息" in lines[0], prompted
    await session_ack(system, recipient, last)
    assert await session_unread(system, recipient) == 0
    prompted = await recipient.prompt()
    assert "点名你" not in prompted["user_text"], prompted


@pytest.mark.parametrize("spelling", ["current", "old", "default"])
async def test_a15_headerless_mcp_resolves_current_old_and_default_readers(system, spelling):
    # Given a session's inbox spans its current, old and default names
    async with system.mcp() as codex:
        _, default, last = await seed_three_names(system, codex)
        readers = {"current": "last-name", "old": "first-name", "default": default}
        # When a Codex HTTP MCP connection queries and acknowledges via each spelling
        assert "X-CC-Session-Id" not in codex.client.headers
        assert [await unread(codex, name) for name in readers.values()] == [3, 3, 3]
        await ack(codex, readers[spelling], last)
        # Then every reader sees the same inbox and can clear all of it
        assert [await unread(codex, name) for name in readers.values()] == [0, 0, 0]
    assert cursors(system) == dict.fromkeys(readers.values(), parse_utc(last["created_at"]))
