"""One current name and several task links, settled from the hosts' hook events."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import timedelta

from aiteam.clock import utc_now
from aiteam.storage.channel_identities import ChannelIdentityStore
from aiteam.types import ChannelDeclarationState

from .world import CC_TOOL, CODEX_TOOL, cc_session, codex_thread


async def _start_cc(api, *sessions):
    for session in sessions:
        api.register_cc(session)
        await api.touch(session)


async def _complete_cc(api, session, call_id, *, observed_at=None, **arguments):
    replay = {} if observed_at is None else {
        "_hook_replay": {"origin_at": observed_at.isoformat(), "attempt": 2},
    }
    return await api.cc("PostToolUse", session, tool_name=CC_TOOL, tool_input=arguments,
                        tool_use_id=call_id, tool_response=[], **replay)


async def _settled(api, session, call_id):
    return next(row for row in await api.declarations(session) if row.call_id == call_id)


async def test_reclaiming_an_old_name_keeps_the_other_name_for_its_inbox(api):
    # Given a session renamed from N to M, N remains in its inbox.
    session = cc_session()
    await _start_cc(api, session)
    await api.declare(session, name="old-desk")
    await api.declare(session, name="current-desk")

    # When the same session takes N back, M becomes an old name.
    await api.declare(session, name="old-desk")
    await api.restart()

    assert {row for row in api.name_rows() if row[2] != "base"} == {
        ("old-desk", session, "declared"), ("current-desk", session, "old"),
    }
    identity = await api.identity(session)
    assert identity.name == "old-desk"
    assert "current-desk" in identity.inbox_names


async def test_declaring_ones_own_default_name_releases_the_current_name(api):
    session, other = cc_session(), cc_session()
    await _start_cc(api, session, other)
    base = (await api.identity(session)).base_name
    await api.declare(session, name="desk")

    # Someone else's default is protected; declaring one's own is a clear.
    refusal = await api.declare(other, name=base)
    cleared = await api.declare(session, name=base)
    await api.restart()

    assert (await api.identity(session)).name == base
    assert ("desk", session, "old") in api.name_rows()
    assert (await _settled(api, other, refusal)).state == ChannelDeclarationState.REJECTED
    assert (await _settled(api, session, cleared)).state == ChannelDeclarationState.APPLIED


async def test_another_session_can_take_an_old_name_while_the_previous_holder_is_present(api):
    first, second = cc_session(), cc_session()
    await _start_cc(api, first, second)
    await api.declare(first, name="handover-desk")
    assert (await api.send(["handover-desk"])).status_code == 201
    await api.declare(first, name="current-desk")

    accepted = await api.declare(second, name="handover-desk")
    await api.restart()

    former, claimant = await api.identity(first), await api.identity(second)
    assert (former.name, claimant.name) == ("current-desk", "handover-desk")
    assert "handover-desk" not in former.inbox_names
    assert "handover-desk" in claimant.inbox_names
    assert (await _settled(api, second, accepted)).from_session_id == first
    assert all(row.state != ChannelDeclarationState.RELEASED for row in await api.declarations(first))


async def test_delayed_takeover_feedback_keeps_the_unread_total_at_transfer(api):
    former, successor = cc_session(), cc_session()
    await _start_cc(api, former, successor)
    await api.declare(former, name="mail-desk")
    message = await api.send(["mail-desk"])
    assert message.status_code == 201
    await api.declare(former, name="other-desk")
    takeover = await api.declare(successor, name="mail-desk")
    assert (await api.send(["mail-desk"])).status_code == 201
    await api.declare(successor, name="successor-desk")
    await api.restart()

    details = (await _settled(api, successor, takeover)).details
    assert details.previous_name == (await api.identity(successor)).base_name
    assert details.new_name == "mail-desk"
    assert details.takeover_from_old_name is True
    assert details.takeover_unread == 1


async def test_delayed_task_feedback_keeps_the_canonical_changes_and_count(api):
    session, first, second = cc_session(), await api.task("First"), await api.task("Second")
    await _start_cc(api, session)
    await api.declare(session, add_tasks=[first])
    change = await api.declare(session, add_tasks=[second[:8]], drop_tasks=[first[:8]])
    await api.declare(session, add_tasks=[first])
    await api.restart()

    details = (await _settled(api, session, change)).details
    assert (details.added_task_ids, details.dropped_task_ids, details.task_count) == ((second,), (first,), 1)


async def test_old_name_cannot_be_taken_if_original_holder_reclaims_it_first(api, monkeypatch):
    holder, claimant = cc_session(), cc_session()
    await _start_cc(api, holder, claimant)
    await api.declare(holder, name="contested-desk")
    await api.declare(holder, name="other-desk")
    assert ("contested-desk", holder, "old") in api.name_rows()
    planned, resume = asyncio.Event(), asyncio.Event()
    original = ChannelIdentityStore.settle

    async def park_claim(self, plan):
        if plan.call.session_id == claimant and not planned.is_set():
            planned.set()
            await resume.wait()
        return await original(self, plan)

    monkeypatch.setattr(ChannelIdentityStore, "settle", park_claim)
    async with asyncio.timeout(10):
        async with asyncio.TaskGroup() as group:
            group.create_task(_complete_cc(api, claimant, "take-old", name="contested-desk"))
            await planned.wait()
            try:
                await api.declare(holder, name="contested-desk")
            finally:
                resume.set()
    await api.restart()

    assert [row for row in api.name_rows() if row[0] == "contested-desk"] == [
        ("contested-desk", holder, "declared"),
    ]
    assert (await _settled(api, claimant, "take-old")).state == ChannelDeclarationState.REJECTED


async def test_late_rename_cannot_take_back_a_name_already_handed_off(api):
    holder, claimant = cc_session(), cc_session()
    await _start_cc(api, holder, claimant)
    await api.declare(holder, name="handover-desk")
    older = utc_now() - timedelta(minutes=1)
    await api.declare(holder, name="current-desk")
    await api.declare(claimant, name="handover-desk")

    await _complete_cc(api, holder, "late-rename", observed_at=older, name="handover-desk")
    await api.restart()

    assert (await api.identity(holder)).name == "current-desk"
    assert (await api.identity(claimant)).name == "handover-desk"
    assert (await _settled(api, holder, "late-rename")).state == ChannelDeclarationState.SUPERSEDED


async def test_multiple_task_links_and_legacy_append_and_clear_persist(api):
    session = cc_session()
    first, second, third = [await api.task(title) for title in ("First", "Second", "Third")]
    await _start_cc(api, session)

    await api.declare(session, add_tasks=[first[:8], second, first])
    await api.declare(session, task_id=third)
    await api.declare(session, drop_tasks=[second[:8]])
    await api.restart()

    identity = await api.identity(session)
    assert set(identity.task_ids) == {first, third}
    assert identity.task_id == first
    assert {row.session_id for row in await api.store.by_task_prefix(api.project_id, third[:8])} == {session}
    assert await api.store.by_task_prefix(api.project_id, second[:8]) == []
    with sqlite3.connect(api.db_path) as connection:
        assert connection.execute("SELECT task_id FROM channel_session_identities").fetchone() == (None,)

    await api.declare(session, task_id="")
    await api.restart()
    assert (await api.identity(session)).task_ids == ()


async def test_full_task_id_resolves_even_when_short_prefix_is_ambiguous(api):
    session = cc_session()
    first = await api.task("First", "01234567-abcd-4455-8899-0123456789ab")
    second = await api.task("Second", "01234567-fedc-4455-8899-0123456789ab")
    await _start_cc(api, session)

    ambiguous = await api.declare(session, name="would-rename", add_tasks=[first[:8]])
    await api.declare(session, add_tasks=[first, second[:12]])
    await api.restart()

    identity = await api.identity(session)
    assert identity.name == identity.base_name
    assert set(identity.task_ids) == {first, second}
    refused = await _settled(api, session, ambiguous)
    assert (refused.state, refused.problem) == (ChannelDeclarationState.REJECTED, "prefix_shared")


async def test_late_task_add_respects_a_tombstone_but_can_add_an_unrelated_task(api):
    session = cc_session()
    dropped, unrelated = [await api.task(title) for title in ("Drop", "Accept")]
    await _start_cc(api, session)
    older = utc_now() - timedelta(minutes=1)
    await api.declare(session, drop_tasks=[dropped])

    await _complete_cc(api, session, "late-add", observed_at=older, add_tasks=[dropped, unrelated])
    await api.restart()

    assert (await api.identity(session)).task_ids == (unrelated,)
    assert await api.store.by_task_prefix(api.project_id, dropped[:8]) == []


async def test_late_task_add_before_legacy_clear_all_cannot_repopulate_it(api):
    session, task = cc_session(), await api.task("Old")
    await _start_cc(api, session)
    older = utc_now() - timedelta(minutes=1)
    await api.declare(session, task_id="")

    await _complete_cc(api, session, "late-add", observed_at=older, add_tasks=[task])
    await api.restart()

    assert (await api.identity(session)).task_ids == ()
    assert (await _settled(api, session, "late-add")).state == ChannelDeclarationState.SUPERSEDED


async def test_codex_completion_redelivery_settles_task_arguments_kept_at_start(api):
    thread, task = codex_thread("ee12"), await api.task()
    await api.codex("SessionStart", thread, source="startup")
    await api.codex("PreToolUse", thread, tool_name=CODEX_TOOL, tool_input={"add_tasks": [task[:8]]},
                    tool_use_id="add-task")
    replay = {"harness": "codex", "hook_event_name": "PostToolUse", "session_id": thread,
              "tool_name": CODEX_TOOL, "tool_call_id": "add-task", "_codex_completion_replay": True,
              "_codex_completion_observed_at": utc_now().isoformat()}

    await api.post(replay)
    await api.restart()

    assert (await api.identity(thread)).task_ids == (task,)
    assert (await _settled(api, thread, "add-task")).add_tasks == [task[:8]]


async def test_concurrent_task_adds_cannot_both_take_the_last_slot(api, monkeypatch):
    session = cc_session()
    await _start_cc(api, session)
    tasks = [await api.task(f"Task {index}") for index in range(21)]
    await api.declare(session, add_tasks=tasks[:19])
    both_planned = asyncio.Event()
    planned = set()
    original = ChannelIdentityStore.settle

    async def rendezvous(self, plan):
        planned.add(plan.call.call_id)
        if len(planned) == 2:
            both_planned.set()
        await both_planned.wait()
        return await original(self, plan)

    monkeypatch.setattr(ChannelIdentityStore, "settle", rendezvous)
    async with asyncio.timeout(10):
        async with asyncio.TaskGroup() as group:
            group.create_task(_complete_cc(api, session, "last-left", add_tasks=[tasks[19]]))
            group.create_task(_complete_cc(api, session, "last-right", add_tasks=[tasks[20]]))
    await api.restart()

    linked = set((await api.identity(session)).task_ids)
    assert set(tasks[:19]) <= linked
    assert len(linked) == 20
    outcomes = [await _settled(api, session, call) for call in ("last-left", "last-right")]
    assert {row.state for row in outcomes} == {ChannelDeclarationState.APPLIED, ChannelDeclarationState.REJECTED}
    assert {row.problem for row in outcomes if row.state == ChannelDeclarationState.REJECTED} == {"task_limit"}
