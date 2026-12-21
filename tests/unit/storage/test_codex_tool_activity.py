"""Codex tool-call state and SQLite round trips at the repository boundary."""

import asyncio
import sqlite3

import pytest
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError

from aiteam.storage.connection import get_engine
from aiteam.storage.repository import StorageRepository
from aiteam.sync.changelog import set_node
from aiteam.sync.context import operation
from aiteam.types import SyncFace


@pytest.fixture
async def activity_db(tmp_path, migrated_db):
    path = tmp_path / "activities.db"
    url = migrated_db(path)
    repo = StorageRepository(db_url=url)
    await repo.init_db()
    engine = get_engine(url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(set_node, "test-node", frozenset({SyncFace.SESSION}))
        yield repo, engine, path
    finally:
        await engine.dispose()


async def _record(repo, *, completed=False, **overrides):
    values = dict(agent_id="agent", session_id="thread", tool_call_id="call", tool_name="Bash")
    return await repo.record_codex_tool_activity(**(values | overrides), completed=completed)


@pytest.mark.parametrize("completed", [False, True], ids=["pre", "post"])
async def test_normal_codex_phase_uses_one_activity_statement(activity_db, completed):
    repo, engine, _ = activity_db
    if completed:
        await _record(repo, input_summary="command", turn_id="turn-1")
    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if "agent_activities" in statement:
            statements.append(statement.split()[0])

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        saved = await _record(repo, completed=completed, output_summary="result")
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)

    assert statements and len(statements) == 1, statements
    assert await repo.list_activities(agent_id="agent") == [saved]
    assert saved.status == ("completed" if completed else "running")
    assert saved.output_summary == ("result" if completed else "")


@pytest.mark.parametrize("completion_first", [False, True], ids=["ordered", "completion-first"])
async def test_duplicates_and_tool_conflict_leave_the_original_activity_and_sync_log(
    activity_db, completion_first,
):
    repo, _, path = activity_db
    with operation("2639b01c-d7ba-4249-a30b-a9f88c84f150", origin="session-owner", staged=False):
        first = await _record(repo, completed=completion_first, input_summary="a" * 510,
                              output_summary="b" * 510, turn_id="original-turn")
    with pytest.raises(ValueError, match="cannot change tool name"):
        await _record(repo, completed=True, tool_name="Read")
    if completion_first:
        finished = first
    else:
        finished = await _record(repo, completed=True, output_summary="b" * 510, turn_id="ignored")
    late_start = await _record(repo, input_summary="late", turn_id="ignored")
    duplicate = await _record(repo, completed=True, output_summary="duplicate", turn_id="ignored")

    assert await repo.list_activities(agent_id="agent") == [finished]
    assert late_start == duplicate == finished
    assert finished.id == first.id
    assert finished.timestamp == first.timestamp
    assert finished.status == "completed"
    assert finished.duration_ms is None
    assert finished.input_summary == "a" * 500
    assert finished.output_summary == "b" * 500
    assert finished.turn_id == "original-turn"
    assert finished.origin_node == "session-owner"

    with sqlite3.connect(path) as connection:
        changes = connection.execute(
            "SELECT kind FROM sync_changes WHERE table_name = 'agent_activities' ORDER BY seq"
        ).fetchall()
    assert changes == ([("I",)] if completion_first else [("I",), ("U",)])


async def test_failed_sqlite_write_does_not_report_a_completion(activity_db):
    repo, _, path = activity_db
    running = await _record(repo)
    with sqlite3.connect(path) as connection:
        connection.execute("""
            CREATE TRIGGER refuse_activity BEFORE INSERT ON agent_activities
            BEGIN SELECT RAISE(ABORT, 'activity write failed'); END
        """)
    with pytest.raises(IntegrityError, match="activity write failed"):
        await _record(repo, completed=True)
    assert await repo.list_activities(agent_id="agent") == [running]


async def test_concurrent_codex_phases_converge_on_one_completion(activity_db):
    repo, _, _ = activity_db
    calls = await asyncio.gather(*(
        _record(repo, completed=index % 2 == 0, input_summary="command",
                output_summary=f"completion {index}", turn_id="turn-1")
        for index in range(48)
    ))

    (saved,) = await repo.list_activities(agent_id="agent")
    assert saved.status == "completed"
    assert saved.output_summary in {f"completion {index}" for index in range(0, 48, 2)}
    assert saved.input_summary == "command"
    assert saved.turn_id == "turn-1"
    assert all(call.id == saved.id for call in calls)
    assert all(calls[index] == saved for index in range(0, 48, 2))
