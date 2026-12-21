from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlalchemy.exc import OperationalError

from aiteam.storage.connection import close_db, get_engine, init_db
from aiteam.storage.models import ProjectModel
from aiteam.storage.session_launches import SessionLaunchStore
from aiteam.types import LaunchOutcome, SessionLaunch


@pytest.fixture
async def db_url(tmp_path, migrated_db):
    url = migrated_db(tmp_path / 'launches.db')
    await init_db(url)
    yield url
    await close_db()


async def stored_reason(db_url, launch_id):
    async with get_engine(db_url).connect() as connection:
        result = await connection.exec_driver_sql("SELECT reason FROM session_launches WHERE id = ?", (launch_id,))
        return result.scalar_one()


async def test_create_retry_keeps_the_original_request(db_url):
    launch = SessionLaunch(
        host="codex",
        cwd="/project/work",
        project_id="project",
        prompt=" 请查看这些资料\n  ",
        source="claude",
        source_name="leader",
        source_session_id="requester",
        created_at=datetime(2026, 12, 11, 8, tzinfo=timezone(timedelta(hours=-8))),
    )
    expected = launch.model_copy(update={"created_at": datetime(2026, 12, 11, 16, tzinfo=UTC)})

    assert await SessionLaunchStore(db_url).create(launch) == expected
    retry = launch.model_copy(update={"prompt": "replacement"})
    assert await SessionLaunchStore(db_url).create(retry) == expected

    saved = await SessionLaunchStore(db_url).get(launch.id)
    assert saved == expected
    assert saved.created_at.tzinfo is UTC


@pytest.mark.parametrize("arrives_first", [True, False], ids=["arrive-first", "finish-first"])
@pytest.mark.parametrize("outcome_status,reason", [
    pytest.param("opened", "", id="opened"),
    pytest.param("manual", "", id="manual"),
    pytest.param("unknown", "window_timeout", id="timeout"),
    pytest.param("unknown", "orca_reply_invalid", id="invalid-receipt"),
])
async def test_arrival_and_window_result_survive_either_order(db_url, arrives_first, outcome_status, reason):
    launch = SessionLaunch(host="codex", cwd="/project", project_id="project", prompt="private")
    store = SessionLaunchStore(db_url)
    await store.create(launch)
    arrived_at = datetime(2026, 12, 12, 7, tzinfo=timezone(timedelta(hours=-8)))
    binding = dict(host="codex", session_id="thread", cwd="/project", launch_id=launch.id, at=arrived_at)
    actual_where = "manual" if outcome_status == "manual" else "orca"
    outcome = LaunchOutcome(status=outcome_status, actual_where=actual_where, reason=reason, detail={"tab": "42"})

    if arrives_first:
        assert (await store.bind(**binding)).status == "arrived"
        assert (await store.finish(launch.id, outcome)).status == "arrived"
    else:
        assert (await store.finish(launch.id, outcome)).status == outcome_status
        assert (await store.bind(**binding)).status == "arrived"

    assert await stored_reason(db_url, launch.id) == ""
    reader = SessionLaunchStore(db_url)
    saved = await reader.get(launch.id)
    assert saved is not None
    assert saved.status == "arrived"
    assert saved.actual_where == actual_where
    assert saved.reason == ""
    assert saved.detail == {"tab": "42"}
    assert saved.arrived_at == datetime(2026, 12, 12, 15, tzinfo=UTC)
    assert saved.arrived_at.tzinfo is UTC
    assert (saved.opened_at is not None) == (outcome_status == "opened")
    assert await store.finish(launch.id, outcome) == saved
    assert await store.create(launch) == saved
    assert await store.bind(**binding) is None
    assert not await reader.has_pending()
    roster = await reader.for_sessions(iter(["thread", "unknown", "thread"]))
    assert set(roster) == {"thread"}
    assert roster["thread"].id == launch.id
    assert roster["thread"].prompt == ""
    assert saved.prompt == "private"


async def test_historical_arrival_hides_the_stale_reason_without_rewriting_the_record(db_url):
    # Given a record left by an older version with an Orca diagnostic and a confirmed arrival
    launch = SessionLaunch(
        host="codex", cwd="/project", project_id="project", prompt="private", actual_where="orca",
        status="arrived", reason="orca_reply_invalid", session_id="thread",
        detail={"reply_field": "result.terminal.handle"}, arrived_at=datetime(2026, 12, 12, 15, tzinfo=UTC),
    )
    await SessionLaunchStore(db_url).create(launch)

    # When reviewing the launch individually or in the project history
    reader = SessionLaunchStore(db_url)

    # Then the arrival is shown without the old reason and the original evidence is preserved
    expected = launch.model_copy(update={"reason": ""})
    assert await reader.get(launch.id) == expected
    assert await reader.list(project_id=launch.project_id, status="arrived") == [expected]
    assert await stored_reason(db_url, launch.id) == launch.reason


async def test_concurrent_codex_claims_bind_once_after_matching_host_and_cwd(db_url):
    launch = SessionLaunch(host="codex", cwd="/project/work", project_id="project", prompt="hello")
    store = SessionLaunchStore(db_url)
    await store.create(launch)
    at = datetime(2026, 12, 12, 13, tzinfo=UTC)

    assert await store.bind(host="codex", session_id="wrong", cwd="/project", launch_id=launch.id, at=at) is None
    assert await store.bind(host="claude_code", session_id="wrong", cwd=launch.cwd, launch_id=launch.id, at=at) is None
    assert await store.bind(host="codex", session_id="wrong", cwd=launch.cwd, at=at) is None
    assert await store.has_pending()

    claims = await asyncio.gather(*(
        SessionLaunchStore(db_url).bind(
            host="codex", session_id=f"thread-{i}", cwd=launch.cwd, launch_id=launch.id, at=at,
        ) for i in range(48)
    ))
    won = [row for row in claims if row is not None]
    assert len(won) == 1
    assert await SessionLaunchStore(db_url).get(launch.id) == won[0]

    another = await store.create(SessionLaunch(host="codex", cwd=launch.cwd, project_id="project", prompt="next"))
    assert await store.bind(
        host="codex", session_id=won[0].session_id, cwd=another.cwd, launch_id=another.id, at=at,
    ) is None
    assert await SessionLaunchStore(db_url).get(another.id) == another


async def test_claude_binds_only_its_reserved_session(db_url):
    launch = SessionLaunch(
        host="claude_code", session_id="reserved", cwd="/project", project_id="project", prompt="Hello",
    )
    store = SessionLaunchStore(db_url)
    await store.create(launch)
    assert await store.for_sessions(["reserved"]) == {}
    at = datetime(2026, 12, 12, 13, tzinfo=UTC)

    assert await store.bind(host="claude_code", session_id="wrong", cwd=launch.cwd, at=at) is None
    assert await store.bind(host="codex", session_id="reserved", cwd=launch.cwd, launch_id=launch.id, at=at) is None
    arrived = await store.bind(host="claude_code", session_id="reserved", cwd="", at=at)
    assert arrived is not None
    assert arrived.id == launch.id and arrived.status == "arrived"
    assert await SessionLaunchStore(db_url).get(launch.id) == arrived


async def test_binding_yields_to_a_busy_database_and_can_retry(db_url):
    store = SessionLaunchStore(db_url)
    launch = await store.create(SessionLaunch(host="codex", cwd="/project", project_id="project", prompt="hello"))
    binding = dict(host="codex", session_id="thread", cwd=launch.cwd, launch_id=launch.id, at=launch.created_at)

    async with get_engine(db_url).connect() as writer:
        await writer.exec_driver_sql("BEGIN IMMEDIATE")
        claim = asyncio.create_task(store.bind(**binding, wait_s=0.15))
        try:
            with pytest.raises(OperationalError, match="database is locked"):
                await asyncio.wait_for(asyncio.shield(claim), timeout=2)
        finally:
            await writer.rollback()
            await asyncio.gather(claim, return_exceptions=True)

    assert await SessionLaunchStore(db_url).get(launch.id) == launch
    assert (await store.bind(**binding)).status == "arrived"


async def test_list_and_counts_use_project_status_and_the_creation_time(db_url):
    store = SessionLaunchStore(db_url)
    since = datetime(2026, 12, 12, 12, tzinfo=UTC)
    first, boundary, newest = [
        await store.create(SessionLaunch(host="codex", cwd="/project", project_id=project_id,
                                         prompt=project_id, created_at=created_at))
        for project_id, created_at in [("one", since - timedelta(days=1)), ("one", since),
                                       ("two", since + timedelta(minutes=1))]
    ]
    await store.finish(first.id, LaunchOutcome(status="unknown", reason="window_timeout"))
    await store.finish(boundary.id, LaunchOutcome(status="opened", actual_where="terminal"))
    await store.finish(newest.id, LaunchOutcome(status="failed", reason="terminal_unavailable"))

    reader = SessionLaunchStore(db_url)
    assert await reader.get("missing") is None
    with pytest.raises(KeyError):
        await store.finish("missing", LaunchOutcome(status="unknown"))
    assert [row.id for row in await reader.list(limit=2)] == [newest.id, boundary.id]
    assert [row.id for row in await reader.list(project_id="one")] == [boundary.id, first.id]
    assert [row.id for row in await reader.list(project_id="one", status="opened")] == [boundary.id]
    assert await reader.list(project_id="two", status="opened") == []
    assert await reader.counts(since) == {
        "total": 2, "preparing": 0, "opened": 1, "manual": 0, "arrived": 0, "failed": 1, "unknown": 0,
    }
    assert await store.bind(host="codex", session_id="thread", cwd=newest.cwd, launch_id=newest.id, at=since) is None


async def test_init_adds_a_local_launch_table_to_an_unmarked_database(tmp_path):
    path = tmp_path / "old.db"
    db_url = f"sqlite+aiosqlite:///{path}"
    raw_time = "2025-06-02 18:31:27.123456"
    project = ("existing", "Existing project", "/project", "kept", "{}", raw_time, raw_time, "")
    async with get_engine(db_url).begin() as connection:
        await connection.run_sync(ProjectModel.__table__.create)
        await connection.exec_driver_sql(
            "INSERT INTO projects "
            "(id, name, root_path, description, config, created_at, updated_at, origin_node) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", project,
        )

    try:
        await init_db(db_url)
        row = SessionLaunch(host="codex", cwd="/project", project_id="existing", prompt="local only")
        store = SessionLaunchStore(db_url)
        assert await store.create(row) == row
        await init_db(db_url)
        assert await SessionLaunchStore(db_url).get(row.id) == row

        with closing(sqlite3.connect(path)) as connection:
            assert connection.execute("PRAGMA user_version").fetchone() == (0,)
            assert connection.execute("SELECT name, created_at FROM projects WHERE id = 'existing'").fetchone() == (
                "Existing project", raw_time,
            )
            changes = connection.execute("SELECT count(*) FROM sync_changes WHERE table_name = 'session_launches'")
            assert changes.fetchone() == (0,)
    finally:
        await close_db()
