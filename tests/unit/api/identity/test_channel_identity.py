"""Channel identities: base names, declarations and how they settle, presence, races.

The world (real app, hosts' payloads, restarts) is tests/unit/api/identity/world.py.
Races between two API processes are two translators (each with its own observer)
on one database file, parked at the point where the rules have decided and the
write has not happened yet; asyncio events order them, nothing sleeps.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

import pytest
from sqlalchemy.exc import OperationalError

from aiteam.api import cc_config_scope, channel_identity, session_presence
from aiteam.api.event_bus import EventBus
from aiteam.api.hook_translator import HookTranslator
from aiteam.clock import utc_now
from aiteam.storage.channel_identities import ChannelIdentityStore
from aiteam.storage.repository import StorageRepository
from aiteam.types import ChannelClaimRejection, ChannelDeclarationState, HarnessId

from .world import CC_TOOL, CODEX_TOOL, SLUG, Api, cc_session, codex_thread

APPLIED, REJECTED, SUPERSEDED = (ChannelDeclarationState.APPLIED, ChannelDeclarationState.REJECTED,
                                 ChannelDeclarationState.SUPERSEDED)


async def _outcome(api: Api, session: str, call: str):
    return next(row for row in await api.declarations(session) if row.call_id == call)


# ======================================================================= names


async def test_session_start_gives_a_base_name_without_a_leader_row(api):
    """An opened, idle session is on the roster; its Leader row still waits for its first activity."""
    session = cc_session("3ca3")
    api.register_cc(session)
    await api.cc("SessionStart", session, source="startup")
    await api.restart()

    identity = await api.identity(session)
    assert identity is not None and identity.base_name == f"cc-{SLUG}-3ca3"
    assert identity.project_id == api.project_id and identity.harness == HarnessId.CLAUDE_CODE
    assert api.stored_folders() == {session: str(api.config)}
    assert await api.repo.find_session_primary_agent(session) is None
    [row] = await api.roster()
    assert (row["name"], row["presence"], row["tasks"]) == (f"cc-{SLUG}-3ca3", "present", [])
    assert "base_name" not in row


async def test_two_ids_alike_in_front_take_longer_suffixes(api):
    first, second = cc_session("3ca30000"), cc_session("3ca31111")
    await api.touch(first)
    await api.touch(second)
    # Codex thread ids are version-7 UUIDs: alike in their first digits (a clock),
    # told apart by the random last group.
    alpha, beta = codex_thread("aaaa0001c962"), codex_thread("aaaa0002b8c9")
    await api.codex("SessionStart", alpha, source="startup")
    await api.codex("SessionStart", beta, source="startup")
    await api.restart()

    names = {sid: (await api.identity(sid)).base_name for sid in (first, second, alpha, beta)}
    assert names == {
        first: f"cc-{SLUG}-3ca3", second: f"cc-{SLUG}-3ca31111",
        alpha: f"codex-{SLUG}-aaaa", beta: f"codex-{SLUG}-aaaa0002",
    }


async def test_sub_agents_child_threads_exec_runs_and_unregistered_folders_get_no_identity(api, tmp_path):
    session, thread = cc_session(), codex_thread("1234abcd5678")
    await api.cc("PreToolUse", session, agent_id="a1b2c3", agent_type="explorer",
                 tool_name="Read", tool_input={"file_path": "x"}, tool_use_id="sub_1")
    await api.codex("SessionStart", thread, source="startup")
    child_thread = codex_thread("9999abcd5678")
    await api.codex("PreToolUse", thread, child=child_thread, tool_name="exec_command",
                    tool_input={"cmd": "true"}, tool_use_id="child_1")
    one_off = codex_thread("eeee0000eeee")
    await api.codex("SessionStart", one_off, source_kind="exec", source="startup")
    for event in ("PreToolUse", "PostToolUse"):
        await api.codex(event, one_off, source_kind="exec", tool_name=CODEX_TOOL, tool_input={"name": "reviewer"},
                        tool_use_id="exec_1", tool_response="{}")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    stranger = cc_session()
    await api.cc("PreToolUse", stranger, cwd=elsewhere, tool_name="Read", tool_input={}, tool_use_id="x_1")
    await api.restart()

    for nobody in (session, child_thread, one_off, stranger):
        assert await api.identity(nobody) is None
    assert (await api.identity(thread)).base_name == f"codex-{SLUG}-1234"
    assert api.name_rows() == [(f"codex-{SLUG}-1234", thread, "base")]


async def test_a_declaration_right_after_the_project_is_registered_applies(api, tmp_path):
    """A session seen outside every project is not looked at again for a minute; its declarations are."""
    later = tmp_path / "later"
    later.mkdir()
    session = cc_session("1a7e")
    api.register_cc(session)
    await api.cc("PreToolUse", session, cwd=later, tool_name="Read", tool_input={}, tool_use_id="early_1")
    project = await api.repo.create_project(name="later", root_path=str(later))
    call = api.next_call()
    for event in ("PreToolUse", "PostToolUse"):
        await api.cc(event, session, cwd=later, tool_name=CC_TOOL, tool_input={"name": "late-comer"},
                     tool_use_id=call, tool_response=[])
    await api.restart()

    identity = await api.identity(session)
    assert identity.project_id == project.id and identity.declared_name == "late-comer"


# ================================================================ declarations


async def test_declare_a_name_and_add_drop_and_clear_tasks(api):
    task_id = await api.task()
    second_id = await api.task(title="Read the proof")
    session = cc_session("5e55")
    api.register_cc(session)
    await api.touch(session)
    await api.declare(session, name="pe2-review", task_id=task_id[:8])
    await api.declare(session, add_tasks=[second_id])
    await api.restart()

    identity = await api.identity(session)
    assert (identity.name, identity.task_ids) == ("pe2-review", (task_id, second_id))
    [row] = await api.roster()
    assert row["name"] == "pe2-review"
    assert row["tasks"] == [{"id": task_id, "title": "S1a"}, {"id": second_id, "title": "Read the proof"}]
    assert {"base_name", "declared_name", "task"}.isdisjoint(row)

    await api.declare(session, name="renamed", drop_tasks=[task_id])
    await api.declare(session, name="")  # tasks left out: remaining task kept
    await api.restart()
    identity = await api.identity(session)
    assert (identity.name, identity.task_ids) == (f"cc-{SLUG}-5e55", (second_id,))
    await api.declare(session, task_id="")
    await api.restart()
    identity = await api.identity(session)
    assert (identity.name, identity.task_ids) == (f"cc-{SLUG}-5e55", ())
    assert [row.state for row in await api.declarations(session)] == [APPLIED] * 5
    assert api.name_rows() == [
        (f"cc-{SLUG}-5e55", session, "base"),
        ("pe2-review", session, "old"),
        ("renamed", session, "old"),
    ]


async def test_declaring_ones_own_base_name_restores_it_as_the_current_name(api):
    session = cc_session("0a0a")
    await api.touch(session)
    await api.declare(session, name="review")
    call = await api.declare(session, name=f"cc-{SLUG}-0a0a")
    await api.restart()

    identity = await api.identity(session)
    assert identity.name == f"cc-{SLUG}-0a0a" and identity.old_names == ("review",)
    assert (await _outcome(api, session, call)).state == APPLIED


INVALID_DECLARATIONS = [
    ("space", {"name": "has space"}, ChannelClaimRejection.NAME_INVALID, "format"),
    ("too-long", {"name": "x" * 65}, ChannelClaimRejection.NAME_INVALID, "format"),
    ("shared-cc", {"name": "leader-cc"}, ChannelClaimRejection.NAME_INVALID, "shared_name"),
    ("shared-codex-upper", {"name": "LEADER-CODEX"}, ChannelClaimRejection.NAME_INVALID, "shared_name"),
    ("task-prefix", {"name": "task-mine"}, ChannelClaimRejection.NAME_INVALID, "task_prefix"),
    ("other-base-name", {"name": "{other_base}"}, ChannelClaimRejection.NAME_INVALID, "base_name"),
    ("not-a-string", {"name": 7}, ChannelClaimRejection.NAME_INVALID, "format"),
    ("unknown-task", {"task_id": "deadbeef"}, ChannelClaimRejection.TASK_INVALID, "not_found"),
    ("task-of-another-project", {"task_id": "{foreign}"}, ChannelClaimRejection.TASK_INVALID, "not_found"),
    ("malformed-task", {"task_id": "not-a-task"}, ChannelClaimRejection.TASK_INVALID, "malformed"),
    ("other-project", {"name": "fine", "project_id": "another-project"}, ChannelClaimRejection.PROJECT_MISMATCH,
     "project_mismatch"),
]


async def test_invalid_declarations_are_rejected_and_the_names_kept(api):
    """Each refusal is recorded with its reason and problem, one row per call; the names stay."""
    session, other = cc_session("0a0a"), cc_session("0b0b")
    await api.touch(session)
    await api.touch(other)
    await api.declare(session, name="kept")
    foreign_project = await api.repo.create_project(name="other", root_path=str(api.root.parent / "other"))
    foreign = await api.repo.create_task(None, "theirs", project_id=foreign_project.id)
    fill = {"{other_base}": f"cc-{SLUG}-0b0b", "{foreign}": foreign.id}
    calls = {}
    for label, arguments, _, _ in INVALID_DECLARATIONS:
        calls[label] = await api.declare(session, **{
            key: fill.get(value, value) if isinstance(value, str) else value for key, value in arguments.items()})
    await api.restart()

    rows = {row.call_id: row for row in await api.declarations(session)}
    assert {label: (rows[call].state, rows[call].reason, rows[call].problem) for label, call in calls.items()} == {
        label: (REJECTED, reason, problem) for label, _, reason, problem in INVALID_DECLARATIONS}
    identity = await api.identity(session)
    assert (identity.name, identity.task_ids) == ("kept", ())


async def test_a_name_held_by_a_present_session_is_not_handed_over(api):
    holder, asker = cc_session("aaaa"), cc_session("bbbb")
    api.register_cc(holder)
    api.register_cc(asker)
    await api.touch(holder)
    await api.touch(asker)
    await api.declare(holder, name="pe2-review")
    call = await api.declare(asker, name="pe2-review")
    await api.restart()

    assert (await api.identity(holder)).declared_name == "pe2-review"
    assert (await api.identity(asker)).declared_name is None
    refused = await _outcome(api, asker, call)
    assert (refused.state, refused.reason, refused.holder) == (
        REJECTED, ChannelClaimRejection.NAME_HELD, "pe2-review")


@pytest.mark.parametrize("gone", ["ended", "pid-reused", "codex-closed"])
async def test_a_name_whose_holder_is_gone_passes_on_with_its_watermark(api, gone):
    """Watermarks stay keyed by the name: what was read stays read, what was not shows up."""
    if gone == "codex-closed":
        holder = codex_thread("0f0f0f0f0f0f")
        await api.codex("SessionStart", holder, source="startup")
        await api.declare(holder, codex=True, name="pe2-review")
    else:
        holder = cc_session("abcd")
        registry = api.register_cc(holder)
        await api.touch(holder)
        await api.declare(holder, name="pe2-review")
    for _ in range(3):
        assert (await api.send(["pe2-review"])).status_code == 201
    messages = (await api.client.get("/api/channels/team:identity/messages")).json()["data"]
    response = await api.client.post("/api/channels/team:identity/read-cursor", json={
        "reader": "pe2-review", "project_id": api.project_id, "last_read_at": messages[1]["created_at"],
    })
    assert response.status_code == 200
    if gone == "ended":
        registry.unlink()
    elif gone == "pid-reused":
        api.register_cc(holder, alive=False)  # the record predates the process now holding its pid
    else:
        leader = (await api.repo.find_session_leaders(holder))[0]
        await api.repo.update_agent(leader.id, last_active_at=utc_now() - timedelta(hours=13))
    successor = cc_session("cdef")
    api.register_cc(successor)
    await api.touch(successor)
    if gone == "codex-closed":
        # Even after thirteen hours the open window holds its name. Closing releases it.
        refused = await api.declare(successor, name="pe2-review")
        assert (await _outcome(api, successor, refused)).reason == ChannelClaimRejection.NAME_HELD
        api.windows.pop(holder)
    call = await api.declare(successor, name="pe2-review")
    await api.restart()

    assert (await api.identity(successor)).declared_name == "pe2-review"
    assert (await api.identity(holder)).declared_name is None
    unread = await api.get("/api/channels/unread", reader="pe2-review", project_id=api.project_id)
    assert unread["total"] == 1  # the two read before stay read; the third shows up
    assert api.cursor_readers() == {"pe2-review"}
    taken = await _outcome(api, successor, call)
    assert (taken.state, taken.from_session_id) == (APPLIED, holder)
    released = [row for row in await api.declarations(holder) if row.state == ChannelDeclarationState.RELEASED]
    assert [(row.want_name, row.holder) for row in released] == [("pe2-review", f"cc-{SLUG}-cdef")]


async def test_one_task_can_be_declared_by_two_sessions_of_either_host(api):
    task_id = await api.task()
    builder, reviewer = cc_session("1111"), codex_thread("2222aaaabbbb")
    api.register_cc(builder)
    await api.touch(builder)
    await api.codex("SessionStart", reviewer, source="startup")
    await api.declare(builder, task_id=task_id)
    await api.declare(reviewer, codex=True, task_id=f"task-{task_id[:8].upper()}")
    await api.restart()

    expected_tasks = [{"id": task_id, "title": "S1a"}]
    assert {row["name"]: row["tasks"] for row in await api.roster(task_id=task_id[:8])} == {
        f"cc-{SLUG}-1111": expected_tasks, f"codex-{SLUG}-2222": expected_tasks,
    }


async def test_a_redelivered_older_declaration_does_not_undo_a_newer_one(api):
    session = cc_session("4444")
    api.register_cc(session)
    await api.touch(session)
    await api.declare(session, name="newer")
    origin = (utc_now() - timedelta(minutes=5)).isoformat()
    await api.cc("PostToolUse", session, tool_name=CC_TOOL, tool_input={"name": "older"}, tool_use_id="late_1",
                 tool_response=[], _hook_replay={"origin_at": origin, "attempt": 2})
    await api.restart()
    assert (await api.identity(session)).declared_name == "newer"
    assert (await _outcome(api, session, "late_1")).state == SUPERSEDED


# ===================================================== Codex completions redelivered


def _replay(api: Api, thread: str, call: str, *, child: str | None = None, observed_at=None) -> dict:
    """A completion as the Codex hook's outbox redelivers it: identifiers only."""
    payload = {"harness": "codex", "hook_event_name": "PostToolUse", "session_id": thread,
               "tool_name": CODEX_TOOL, "tool_call_id": call, "_codex_completion_replay": True,
               "_codex_completion_observed_at": (observed_at or utc_now()).isoformat()}
    if child:
        payload["agent_id"] = child
    return payload


async def test_a_codex_completion_redelivered_settles_from_the_arguments_kept_at_its_start(api):
    thread = codex_thread("3333aaaabbbb")
    await api.codex("SessionStart", thread, source="startup")
    await api.codex("PreToolUse", thread, tool_name=CODEX_TOOL, tool_input={"name": "late-name"},
                    tool_use_id="call_x")
    assert (await api.identity(thread)).declared_name is None  # its start only keeps the arguments
    await api.post(_replay(api, thread, "call_x"))
    await api.restart()

    assert (await api.identity(thread)).declared_name == "late-name"
    assert [(row.call_id, row.state) for row in await api.declarations(thread)] == [("call_x", APPLIED)]


async def test_a_codex_declaration_the_database_refused_costs_the_hook_nothing(api, monkeypatch):
    """Codex sends its completion again; a Claude Code call is made up for from its transcript
    instead (tests/unit/api/test_tool_call_reconcile_records.py)."""
    thread = codex_thread("4444aaaabbbb")
    await api.codex("SessionStart", thread, source="startup")
    settle = ChannelIdentityStore.settle

    async def refuse(self, plan):
        raise OperationalError("UPDATE", {}, Exception("database is locked"))

    monkeypatch.setattr(ChannelIdentityStore, "settle", refuse)
    call = await api.declare(thread, codex=True, name="late-name")
    assert (await api.identity(thread)).declared_name is None
    monkeypatch.setattr(ChannelIdentityStore, "settle", settle)
    await api.post(_replay(api, thread, call))
    await api.restart()
    assert (await api.identity(thread)).declared_name == "late-name"


async def test_a_call_is_settled_once_whatever_arrives_twice(api):
    """Delivered, then redelivered twice (the first receipt was lost): one outcome, told once."""
    thread = codex_thread("5151aaaabbbb")
    await api.codex("SessionStart", thread, source="startup")
    started = utc_now()
    await api.codex("PreToolUse", thread, tool_name=CODEX_TOOL, tool_input={"name": "once"}, tool_use_id="c_1")
    await api.codex("PostToolUse", thread, tool_name=CODEX_TOOL, tool_input={"name": "once"},
                    tool_use_id="c_1", tool_response="{}")
    first = await api.identity(thread)
    for _ in range(2):
        await api.post(_replay(api, thread, "c_1", observed_at=started))
    await api.restart()

    rows = await api.declarations(thread)
    assert [(row.call_id, row.state) for row in rows] == [("c_1", APPLIED)]
    identity = await api.identity(thread)
    assert identity.declared_name == "once" and identity.name_applied_at == first.name_applied_at
    note = (await api.prompt(thread, host="codex"))["model_text"]
    assert note.count("once") == 2  # the names line and the one outcome
    assert "once" not in (await api.prompt(thread, host="codex"))["model_text"]


async def test_a_name_too_long_stays_too_long_when_settled_from_what_its_start_kept(api):
    thread = codex_thread("3434aaaabbbb")
    await api.codex("SessionStart", thread, source="startup")
    await api.codex("PreToolUse", thread, tool_name=CODEX_TOOL, tool_input={"name": "a" * 65}, tool_use_id="long_1")
    await api.post(_replay(api, thread, "long_1"))  # the full completion was lost
    await api.restart()

    refused = await _outcome(api, thread, "long_1")
    assert (refused.state, refused.reason, refused.problem) == (REJECTED, ChannelClaimRejection.NAME_INVALID,
                                                                "format")
    assert [kind for _, session, kind in api.name_rows() if session == thread] == ["base"]


async def test_a_completion_and_a_redelivery_of_the_same_arguments_settle_alike(api):
    """Spaces in front of a task's 8-character prefix and one character after it: refused either way."""
    task_id = await api.task()
    reference = " " * 57 + task_id[:8] + "x"
    whole, replayed = codex_thread("3636aaaabbbb"), codex_thread("3737aaaabbbb")
    for thread in (whole, replayed):
        await api.codex("SessionStart", thread, source="startup")
        await api.codex("PreToolUse", thread, tool_name=CODEX_TOOL, tool_input={"task_id": reference},
                        tool_use_id=f"ref_{thread[-4:]}")
    await api.codex("PostToolUse", whole, tool_name=CODEX_TOOL, tool_input={"task_id": reference},
                    tool_use_id=f"ref_{whole[-4:]}", tool_response="{}")
    await api.post(_replay(api, replayed, f"ref_{replayed[-4:]}"))
    await api.restart()

    outcomes = [await _outcome(api, thread, f"ref_{thread[-4:]}") for thread in (whole, replayed)]
    assert {(row.state, row.reason, row.problem) for row in outcomes} == {
        (REJECTED, ChannelClaimRejection.TASK_INVALID, "malformed")}
    assert (await api.identity(whole)).task_ids == (await api.identity(replayed)).task_ids == ()


async def test_a_completion_that_left_its_arguments_out_settles_from_its_start(api):
    """No tool_input at all is not a call with none: only an explicit {} changes nothing."""
    session = cc_session("3535")
    api.register_cc(session)
    await api.touch(session)
    await api.cc("PreToolUse", session, tool_name=CC_TOOL, tool_input={"name": "kept-name"}, tool_use_id="bare_1")
    await api.cc("PostToolUse", session, tool_name=CC_TOOL, tool_use_id="bare_1", tool_response=[])
    await api.cc("PreToolUse", session, tool_name=CC_TOOL, tool_input={}, tool_use_id="empty_1")
    await api.cc("PostToolUse", session, tool_name=CC_TOOL, tool_input={}, tool_use_id="empty_1", tool_response=[])
    await api.restart()

    assert (await api.identity(session)).declared_name == "kept-name"
    assert [(row.call_id, row.state) for row in await api.declarations(session)] == [
        ("bare_1", APPLIED), ("empty_1", APPLIED)]


async def test_a_child_threads_redelivered_completion_changes_nothing(api):
    thread, child = codex_thread("6161aaaabbbb"), codex_thread("6262aaaabbbb")
    await api.codex("SessionStart", thread, source="startup")
    await api.codex("PreToolUse", thread, child=child, tool_name=CODEX_TOOL, tool_input={"name": "kid"},
                    tool_use_id="k_1")
    await api.post(_replay(api, thread, "k_1", child=child))
    await api.restart()
    assert (await api.identity(thread)).declared_name is None
    assert await api.identity(child) is None and await api.declarations(thread) == []


# ============================================================== order and races


async def test_declarations_of_different_fields_both_hold_whatever_order(api):
    """c1 sets the name, c2 (newer) the task; c2 settles first, c1 arrives late: both stay."""
    task_id = await api.task()
    thread = codex_thread("7171aaaabbbb")
    await api.codex("SessionStart", thread, source="startup")
    t1 = utc_now()
    await api.codex("PreToolUse", thread, tool_name=CODEX_TOOL, tool_input={"name": "named-late"},
                    tool_use_id="c1")
    await api.declare(thread, codex=True, add_tasks=[task_id])
    await api.post(_replay(api, thread, "c1", observed_at=t1))
    await api.restart()

    identity = await api.identity(thread)
    assert (identity.name, identity.task_ids) == ("named-late", (task_id,))
    assert {row.state for row in await api.declarations(thread)} == {APPLIED}
    assert all(row.superseded == "" for row in await api.declarations(thread))


async def test_a_partly_superseded_call_says_which_part_did_not_take(api, monkeypatch):
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    task_id = await api.task()
    thread = codex_thread("7272aaaabbbb")
    await api.codex("SessionStart", thread, source="startup")
    t1 = utc_now()
    await api.codex("PreToolUse", thread, tool_name=CODEX_TOOL,
                    tool_input={"name": "older-name", "add_tasks": [task_id]}, tool_use_id="c1")
    await api.declare(thread, codex=True, name="newer-name")
    await api.post(_replay(api, thread, "c1", observed_at=t1))
    await api.restart()

    identity = await api.identity(thread)
    assert (identity.name, identity.task_ids) == ("newer-name", (task_id,))
    late = await _outcome(api, thread, "c1")
    assert (late.state, late.superseded) == (APPLIED, "name")
    note = (await api.prompt(thread, host="codex", context_gen="g1"))["model_text"]
    assert f"Added tasks `{task_id}`" in note
    assert "name `older-name` did not take effect" in note


async def test_equal_times_the_first_settled_wins(api):
    session = cc_session("e9e9")
    api.register_cc(session)
    await api.touch(session)
    identity = await api.identity(session)
    at = utc_now()
    first = channel_identity.declaration(identity, {"name": "first"}, call_id="tie_1")
    second = channel_identity.declaration(identity, {"name": "second"}, call_id="tie_2")
    await channel_identity.settle(api.repo, identity, first, at=at)
    await channel_identity.settle(api.repo, identity, second, at=at)
    await api.restart()

    assert (await api.identity(session)).declared_name == "first"
    assert [(row.call_id, row.state) for row in await api.declarations(session)] == [
        ("tie_1", APPLIED), ("tie_2", SUPERSEDED)]


class _Process:
    """A second API process on the same database file: its own repository and translator."""

    def __init__(self, api: Api) -> None:
        self.repo = StorageRepository(db_url=api.db_url)
        self.translator = HookTranslator(repo=self.repo, event_bus=EventBus(repo=self.repo))


@pytest.fixture()
def park_write(monkeypatch):
    """Park the next settling write of a chosen session until released (one parked call at a time)."""
    original = ChannelIdentityStore.settle
    gates: dict[str, tuple[asyncio.Event, asyncio.Event]] = {}

    async def settle(self, plan):
        gate = gates.pop(plan.call.session_id, None)
        if gate is not None:
            gate[0].set()
            await gate[1].wait()
        return await original(self, plan)

    monkeypatch.setattr(ChannelIdentityStore, "settle", settle)

    def arm(session_id: str) -> tuple[asyncio.Event, asyncio.Event]:
        gates[session_id] = (asyncio.Event(), asyncio.Event())
        return gates[session_id]

    return arm


async def test_interleave_a_declared_name_and_a_base_name_leave_one_holder(api, park_write):
    """A decides a name is free and parks; B gives that same name to a new session as its base name."""
    first, second = cc_session("1100"), cc_session("abcd2222")
    api.register_cc(first)
    await api.touch(first)
    other = _Process(api)
    reached, release = park_write(first)
    wanted = f"cc-{SLUG}-abcd"
    declaring = asyncio.create_task(api.translator.handle_event(api.cc_payload(
        "PostToolUse", first, tool_name=CC_TOOL, tool_input={"name": wanted}, tool_use_id="race_1",
        tool_response=[])))
    await reached.wait()
    await other.translator.handle_event(api.cc_payload("SessionStart", second, source="startup"))
    release.set()
    await asyncio.wait_for(declaring, 30)
    await api.restart()

    assert [row for row in api.name_rows() if row[0] == wanted] == [(wanted, second, "base")]
    refused = await _outcome(api, first, "race_1")
    assert (refused.state, refused.reason, refused.problem) == (REJECTED, ChannelClaimRejection.NAME_INVALID,
                                                                "base_name")
    assert (await api.store.by_name(api.project_id, wanted)).session_id == second


async def test_a_base_name_after_a_declared_one_takes_a_longer_suffix(api):
    first, second = cc_session("1100"), cc_session("abcd2222")
    api.register_cc(first)
    await api.touch(first)
    await api.declare(first, name=f"cc-{SLUG}-abcd")
    await api.cc("SessionStart", second, source="startup")
    await api.restart()
    assert (await api.identity(second)).base_name == f"cc-{SLUG}-abcd2222"
    assert (await api.identity(first)).declared_name == f"cc-{SLUG}-abcd"


async def test_interleave_an_older_declaration_never_undoes_a_newer_one(api, park_write):
    """A settles c1 (older) and parks before writing; B settles c2 (newer); A goes on."""
    session = cc_session("2200")
    api.register_cc(session)
    await api.touch(session)
    other = _Process(api)
    identity = await api.identity(session)
    t1 = utc_now()
    older = channel_identity.declaration(identity, {"name": "older"}, call_id="c1")
    newer = channel_identity.declaration(identity, {"name": "newer"}, call_id="c2")
    reached, release = park_write(session)
    first = asyncio.create_task(channel_identity.settle(api.repo, identity, older, at=t1))
    await reached.wait()
    await channel_identity.settle(other.repo, identity, newer, at=utc_now())
    release.set()
    await asyncio.wait_for(first, 30)
    await api.restart()

    assert (await api.identity(session)).declared_name == "newer"
    assert [(row.call_id, row.state) for row in await api.declarations(session)] == [
        ("c1", SUPERSEDED), ("c2", APPLIED)]
    note = (await api.prompt(session))["model_text"]
    assert "newer" in note and "older" not in note


async def test_interleave_a_completion_held_up_on_its_way_keeps_the_time_it_arrived(api, monkeypatch):
    """The earlier completion waits for its Leader row; a later one settles meanwhile; the earlier never undoes it."""
    session = cc_session("2300")
    api.register_cc(session)
    await api.touch(session)
    reached, release = asyncio.Event(), asyncio.Event()
    original = HookTranslator._ensure_session_leader

    async def held_up(self, payload):
        if payload.get("tool_use_id") == "early":
            reached.set()
            await release.wait()
        return await original(self, payload)

    monkeypatch.setattr(HookTranslator, "_ensure_session_leader", held_up)

    def completion(call: str, name: str) -> dict:
        return api.cc_payload("PostToolUse", session, tool_name=CC_TOOL, tool_input={"name": name},
                              tool_use_id=call, tool_response=[])

    early = asyncio.create_task(api.translator.handle_event(completion("early", "early-name")))
    await reached.wait()
    await api.translator.handle_event(completion("late", "late-name"))
    release.set()
    await asyncio.wait_for(early, 30)
    await api.restart()

    assert (await api.identity(session)).declared_name == "late-name"
    assert {row.call_id: row.state for row in await api.declarations(session)} == {
        "early": SUPERSEDED, "late": APPLIED}


async def test_interleave_a_name_kept_after_it_passed_on_is_not_reported_kept(api, park_write):
    """B judges the holder gone and parks; the holder comes back, re-declares and parks; B commits first."""
    holder, asker = cc_session("2400"), cc_session("2411")
    registry = api.register_cc(holder)
    api.register_cc(asker)
    await api.touch(holder)
    await api.touch(asker)
    await api.declare(holder, name="pe2-review")
    registry.unlink()

    def completion(session: str, call: str) -> dict:
        return api.cc_payload("PostToolUse", session, tool_name=CC_TOOL, tool_input={"name": "pe2-review"},
                              tool_use_id=call, tool_response=[])

    taken, release_taking = park_write(asker)
    taking = asyncio.create_task(api.translator.handle_event(completion(asker, "take_1")))
    await taken.wait()
    api.register_cc(holder)
    kept, release_keeping = park_write(holder)
    keeping = asyncio.create_task(api.translator.handle_event(completion(holder, "keep_1")))
    await kept.wait()
    release_taking.set()
    await asyncio.wait_for(taking, 30)
    release_keeping.set()
    await asyncio.wait_for(keeping, 30)
    await api.restart()

    assert [row for row in api.name_rows() if row[0] == "pe2-review"] == [("pe2-review", asker, "declared")]
    assert (await _outcome(api, asker, "take_1")).state == APPLIED
    refused = await _outcome(api, holder, "keep_1")
    assert (refused.state, refused.reason) == (REJECTED, ChannelClaimRejection.NAME_HELD)


async def test_concurrent_declarations_of_one_name_leave_exactly_one_holder(api, caplog):
    """48 present Claude Code sessions ask for the same name at once; the losers record why.

    The completions go straight into the translator, all in flight together: the
    HTTP layer admits five hook requests at a time, which staggers them enough to
    hide a missing guard. Set up with the production calls a session's first event
    makes (its Leader row, its identity row), not 48 Leader births. No lock holds
    them apart: the database does, and no write may fail on a lock (a transaction
    that reads before it writes would, under WAL).
    """
    team = await api.repo.create_team(name="cc-sessions", mode="coordinate")
    sessions = [cc_session(f"{n:04x}") for n in range(48)]
    for session in sessions:
        api.register_cc(session)
        leader = await api.repo.create_agent(team_id=team.id, name="Leader", role="leader",
                                             source="hook", session_id=session)
        await api.repo.update_agent(leader.id, project_id=api.project_id, harness=HarnessId.CLAUDE_CODE,
                                    last_active_at=utc_now())
        await channel_identity.ensure_identity(api.store, session_id=session, harness=HarnessId.CLAUDE_CODE,
                                               project_id=api.project_id, project_root=str(api.root),
                                               cwd=str(api.root))
        await cc_config_scope.session_folder(session, api.config)  # as its events' transcripts say
    caplog.set_level(logging.WARNING)
    await asyncio.gather(*(
        api.translator.handle_event(api.cc_payload("PostToolUse", session, tool_name=CC_TOOL,
                                                   tool_input={"name": "hot-name"}, tool_use_id=f"race_{n}",
                                                   tool_response=[]))
        for n, session in enumerate(sessions)
    ))
    await api.restart()

    assert [row for row in api.name_rows() if row[0] == "hot-name"].__len__() == 1
    outcomes = [row for session in sessions for row in await api.declarations(session)]
    assert sorted(row.state for row in outcomes) == sorted([APPLIED] + [REJECTED] * 47)
    assert {row.reason for row in outcomes if row.state == REJECTED} == {ChannelClaimRejection.NAME_HELD}
    logged = caplog.text
    assert "database is locked" not in logged and "OperationalError" not in logged
    assert "observation failed" not in logged


async def test_another_projects_first_event_does_not_wait_for_a_declaration(api, monkeypatch, tmp_path):
    """A declaration parked in the presence check holds up no other session's first event."""
    holder, asker = cc_session("3300"), cc_session("3311")
    api.register_cc(holder)
    api.register_cc(asker)
    await api.touch(holder)
    await api.touch(asker)
    await api.declare(holder, name="slow-name")
    reached, release = asyncio.Event(), asyncio.Event()
    original = session_presence.of

    async def parked(store, identity, **kwargs):
        reached.set()
        await release.wait()
        return await original(store, identity, **kwargs)

    monkeypatch.setattr(session_presence, "of", parked)
    other_root = tmp_path / "other"
    other_root.mkdir()
    await api.repo.create_project(name="other", root_path=str(other_root))
    declaring = asyncio.create_task(api.translator.handle_event(api.cc_payload(
        "PostToolUse", asker, tool_name=CC_TOOL, tool_input={"name": "slow-name"}, tool_use_id="slow_1",
        tool_response=[])))
    await reached.wait()
    newcomer = cc_session("3322")
    await asyncio.wait_for(api.translator.handle_event(api.cc_payload(
        "SessionStart", newcomer, cwd=other_root, source="startup")), 30)
    assert (await api.identity(newcomer)) is not None and not declaring.done()
    release.set()
    await asyncio.wait_for(declaring, 30)


# ===================================================================== presence


async def test_after_an_api_restart_a_live_holder_keeps_its_name(api):
    """The holder runs from a config folder that is neither the API's own nor the asker's.

    After the restart the API has nothing in memory, and the holder has not been
    active since: only the folder stored before the restart says where to look.
    """
    elsewhere = api.config_folder("cc-config-b")
    holder, asker = cc_session("4400"), cc_session("4411")
    api.register_cc(holder)
    api.register_cc(asker, config=elsewhere)
    await api.touch(holder)
    await api.touch(asker, config=elsewhere)
    await api.declare(holder, name="pe2-review")
    await api.restart()
    call = await api.declare(asker, config=elsewhere, name="pe2-review")
    await api.restart()

    assert api.stored_folders()[holder] == str(api.config)
    assert (await api.identity(holder)).declared_name == "pe2-review"
    refused = await _outcome(api, asker, call)
    assert (refused.state, refused.reason) == (REJECTED, ChannelClaimRejection.NAME_HELD)


async def test_after_an_api_restart_a_gone_holder_passes_the_name_on_and_hears_of_it(api, monkeypatch):
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    holder, asker = cc_session("4500"), cc_session("4511")
    registry = api.register_cc(holder)
    api.register_cc(asker)
    await api.touch(holder)
    await api.touch(asker)
    await api.declare(holder, name="pe2-review")
    await api.restart()
    registry.unlink()
    await api.declare(asker, name="pe2-review")
    await api.restart()

    assert (await api.identity(asker)).declared_name == "pe2-review"
    back = (await api.prompt(holder))["model_text"]
    assert "Another session took over your former name `pe2-review` while you were away." in back
    assert "Its unread messages went to that session." in back
    assert f"Your current name is `cc-{SLUG}-4500`." in back
    [released] = [row for row in await api.declarations(holder) if row.state == ChannelDeclarationState.RELEASED]
    assert released.holder == f"cc-{SLUG}-4511"


async def test_a_registry_folder_that_cannot_be_listed_is_unknown_not_gone(api):
    """The holder's sessions/ is moved away over an API restart; back and empty, it says the holder left."""
    elsewhere = api.config_folder("cc-config-b")
    holder, asker = cc_session("4800"), cc_session("4811")
    api.register_cc(holder)
    api.register_cc(asker, config=elsewhere)
    await api.touch(holder)
    await api.touch(asker, config=elsewhere)
    await api.declare(holder, name="pe2-review")
    registry = api.config / "sessions"
    registry.rename(api.config / "sessions.moved")
    await api.restart()
    unsure = await api.declare(asker, config=elsewhere, name="pe2-review")
    registry.mkdir()
    passed = await api.declare(asker, config=elsewhere, name="pe2-review")
    await api.restart()

    refused = await _outcome(api, asker, unsure)
    assert (refused.state, refused.reason) == (REJECTED, ChannelClaimRejection.NAME_UNCONFIRMED)
    assert (await _outcome(api, asker, passed)).state == APPLIED
    assert (await api.identity(asker)).declared_name == "pe2-review"


async def test_late_copies_of_events_from_the_old_folder_leave_the_session_where_it_moved(api):
    """New folder @1, new folder @3, then from the old one: a duplicate, and a redelivery dated @2."""
    old, new, third = api.config, api.config_folder("cc-config-new"), api.config_folder("cc-config-c")
    holder, asker = cc_session("4900"), cc_session("4911")
    api.register_cc(holder)
    await api.cc("PreToolUse", holder, tool_name="Read", tool_input={}, tool_use_id="old_1")
    await api.declare(holder, name="pe2-review")
    (old / "sessions" / f"{holder}.json").unlink()
    api.register_cc(holder, config=new)
    await api.touch(holder, config=new)
    between = utc_now()
    await api.touch(holder, config=new)
    await api.cc("PreToolUse", holder, tool_name="Read", tool_input={}, tool_use_id="old_1")
    await api.cc("PreToolUse", holder, tool_name="Read", tool_input={}, tool_use_id="old_2",
                 _hook_replay={"origin_at": between.isoformat(), "attempt": 2})
    assert api.stored_folders()[holder] == str(new)
    await api.restart()
    api.register_cc(asker, config=third)
    call = await api.declare(asker, config=third, name="pe2-review")
    await api.restart()

    assert api.stored_folders()[holder] == str(new)
    refused = await _outcome(api, asker, call)
    assert (refused.state, refused.reason) == (REJECTED, ChannelClaimRejection.NAME_HELD)


async def test_a_half_written_registry_is_unknown_not_gone(api):
    holder, asker = cc_session("4600"), cc_session("4611")
    registry = api.register_cc(holder)
    api.register_cc(asker)
    await api.touch(holder)
    await api.touch(asker)
    await api.declare(holder, name="pe2-review")
    registry.write_text('{"pid": 1, "sessionId": "', encoding="utf-8")  # caught mid-write
    call = await api.declare(asker, name="pe2-review")
    await api.restart()

    assert (await api.identity(holder)).declared_name == "pe2-review"
    refused = await _outcome(api, asker, call)
    assert (refused.reason, refused.holder) == (ChannelClaimRejection.NAME_UNCONFIRMED, "pe2-review")
    by_name = {row["base_name"]: row["presence"] for row in await api.roster(include_history=True)}
    assert by_name[f"cc-{SLUG}-4600"] == "unknown"


async def test_unknown_turns_absent_after_twelve_quiet_hours(api):
    """A session that never said its folder: unknown while recently active, absent after 12 quiet hours."""
    holder = cc_session("4700")
    event = api.cc_payload("PreToolUse", holder, tool_name="Read", tool_input={}, tool_use_id="q_1")
    del event["transcript_path"]
    await api.post(event)
    await api.restart()
    store = api.store
    identity = await store.get(holder)
    assert holder not in api.stored_folders()
    assert await session_presence.of(store, identity) == "unknown"
    leader = (await api.repo.find_session_leaders(holder))[0]
    await api.repo.update_agent(leader.id, last_active_at=utc_now() - timedelta(hours=13))
    old = identity.model_copy(update={"created_at": utc_now() - timedelta(hours=13)})
    assert await session_presence.of(store, old) == "absent"


async def test_roster_groups_present_unknown_absent_with_their_fields(api):
    task_id = await api.task(title="Wire the roster")
    worktree = api.root / ".worktrees" / "wake"
    worktree.mkdir(parents=True)
    gone, here, thread, unsure = cc_session("7777"), cc_session("8888"), codex_thread("9999aaaabbbb"), \
        cc_session("6666")
    await api.cc("PreToolUse", gone, cwd=worktree, tool_name="Read", tool_input={}, tool_use_id="g_1")
    api.register_cc(here, name="ai-team-os-65")
    await api.touch(here)
    await api.declare(here, name="pe2-review", add_tasks=[task_id])
    await api.codex("SessionStart", thread, source="startup")
    unsure_folder = api.config_folder("cc-config-unsure")  # a record there is caught mid-write
    (api.register_cc(unsure, config=unsure_folder)).write_text("{", encoding="utf-8")
    await api.touch(unsure, config=unsure_folder)
    await api.restart()

    rows = await api.roster(headers={"X-CC-Session-Id": here}, include_history=True)
    assert [row["presence"] for row in rows] == ["present", "present", "unknown", "absent"]
    mine = next(row for row in rows if row["is_you"])
    assert mine["base_name"] == f"cc-{SLUG}-8888" and mine["cc_session_name"] == "ai-team-os-65"
    assert mine["cwd"] == "." and mine["last_active_at"] is not None
    assert mine["name"] == "pe2-review"
    assert mine["tasks"] == [{"id": task_id, "title": "Wire the roster"}]
    absent = rows[-1]
    assert absent["base_name"] == f"cc-{SLUG}-7777" and absent["cwd"] == ".worktrees/wake"
    assert not absent["is_you"] and absent["cc_session_name"] == ""
    [compact] = await api.roster(limit=1)
    assert compact["name"] == rows[0]["name"] and "base_name" not in compact
    assert (await api.client.get("/api/channels/identities", params={"project_id": api.project_id,
                                                                       "limit": 201})).status_code == 422
    assert (await api.client.get("/api/channels/identities", params={"project_id": " "})).status_code == 400


# ======================================================================== trace


async def test_identity_flows_write_no_event_rows(api):
    """Declarations, refusals and passed-on names stay out of the events table that syncs and older versions read."""
    holder, asker = cc_session("5500"), cc_session("5511")
    registry = api.register_cc(holder)
    api.register_cc(asker)
    await api.touch(holder)
    await api.touch(asker)
    await api.declare(holder, name="traced")
    await api.declare(asker, name="traced")
    registry.unlink()
    await api.declare(asker, name="traced")
    await api.declare(asker, name="leader-cc")
    await api.restart()

    import sqlite3

    with sqlite3.connect(api.db_path) as connection:
        kinds = {row[0] for row in connection.execute("SELECT DISTINCT type FROM events")}
    assert not {kind for kind in kinds if kind.startswith("channel.identity")}
    states = [row.state for row in await api.declarations(asker)]
    assert states == [REJECTED, APPLIED, REJECTED]
    assert [row.state for row in await api.declarations(holder)] == [APPLIED, ChannelDeclarationState.RELEASED]
