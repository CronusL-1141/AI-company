"""A governance round reads the rows it acts on: what is over and done costs it nothing.

One round used to read every team several times over, and every closed team's members
or meetings one team at a time; a transcript without a usage line was read again every
round. Each case here goes red with that reading put back. The database is a file, so
the statements counted are those SQLite runs.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import event, select

from aiteam.api import agent_context, usage_remeasure
from aiteam.api.event_bus import EventBus
from aiteam.api.state_reaper import StateReaper
from aiteam.clock import utc_now
from aiteam.loop.watchdog import WatchdogChecker, WatchdogRunner
from aiteam.storage.connection import get_engine, get_session
from aiteam.storage.models import AgentModel, MeetingMessageModel, MeetingModel, TeamModel
from aiteam.storage.repository import StorageRepository
from aiteam.types import AgentStatus, MeetingStatus

CONTAINER = {"kind": "session", "owner_session_id": "0def8f84-3b72-4b09-ae42-b13365ffeb65"}


@pytest_asyncio.fixture
async def repo(tmp_path, migrated_db):
    url = migrated_db(tmp_path / "reads.sqlite")
    repo = StorageRepository(db_url=url)
    await repo.init_db()
    try:
        yield repo
    finally:
        await get_engine(url).dispose()


@pytest.fixture
def config_folder(tmp_path, monkeypatch):
    folder = tmp_path / "claude"
    (folder / "teams" / "at-work").mkdir(parents=True)
    (folder / "teams" / "at-work" / "config.json").write_text(json.dumps({"members": [{"name": "builder"}]}))
    (folder / "projects").mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(folder))
    monkeypatch.setitem(agent_context._index_cache, "built_at", float("-inf"))
    return folder


@pytest.fixture
def reaper(repo, config_folder) -> StateReaper:
    bus = EventBus(repo)
    bus.emit = AsyncMock()
    return StateReaper(repo, bus)


async def _closed_teams(repo: StorageRepository, numbers: range) -> None:
    """Old session containers kept for the usage on their members, each with a concluded meeting."""
    long_ago = utc_now() - timedelta(days=20)
    for number in numbers:
        team = await repo.create_team(name=f"session-{number:08d}", mode="coordinate", config=dict(CONTAINER))
        for name in ("one", "two"):
            agent = await repo.create_agent(team_id=team.id, name=name, role="worker", source="hook")
            await repo.update_agent(agent.id, status=AgentStatus.OFFLINE, last_active_at=long_ago,
                                    tokens_measured_at=long_ago)
        meeting = await repo.create_meeting(team_id=team.id, topic="over", participants=["one"])
        await repo.update_meeting(meeting.id, status=MeetingStatus.CONCLUDED.value, concluded_at=long_ago)
        async with get_session(repo._db_url) as session:
            row = await session.get(TeamModel, team.id)
            row.status, row.created_at, row.updated_at = "completed", long_ago, long_ago


async def _reads(repo: StorageRepository, monkeypatch, step: Callable[[], Awaitable[None]]) -> tuple[int, int]:
    """(statements run, team and agent rows loaded whole) by one ``step``."""
    statements, loaded = [], []
    engine = get_engine(repo._db_url).sync_engine

    def ran(_connection, _cursor, statement, *_):
        statements.append(statement)

    with monkeypatch.context() as patch:
        for model in (TeamModel, AgentModel, MeetingModel):
            original = model.to_pydantic
            patch.setattr(model, "to_pydantic", lambda row, original=original: loaded.append(row) or original(row))
        event.listen(engine, "before_cursor_execute", ran)
        try:
            await step()
        finally:
            event.remove(engine, "before_cursor_execute", ran)
    return len(statements), len(loaded)


@pytest.mark.parametrize("name", [
    "busy_agents", "meeting_expiry", "stale_teams", "purge_containers", "agent_liveness", "watermark_backfill",
    "watchdog",
])
async def test_closed_teams_add_nothing_to_what_a_step_reads(repo, reaper, monkeypatch, name):
    team = await repo.create_team(name="at-work", mode="coordinate")
    agent = await repo.create_agent(team_id=team.id, name="builder", role="worker", source="hook")
    await repo.update_agent(agent.id, status=AgentStatus.BUSY, last_active_at=utc_now())
    await _closed_teams(repo, range(1))
    watchdog = WatchdogRunner(WatchdogChecker(repo), reaper._event_bus)
    if name == "busy_agents":  # the part of a round before its steps
        monkeypatch.setattr(reaper, "_run_cycle_steps", AsyncMock())
    step = {
        "busy_agents": lambda: reaper._reap_cycle_for_repo(repo),
        "meeting_expiry": lambda: reaper._check_meeting_expiry(utc_now()),
        "stale_teams": lambda: reaper._check_stale_teams(utc_now()),
        "purge_containers": reaper._purge_spent_session_containers,
        "agent_liveness": reaper._check_agent_liveness,
        "watermark_backfill": reaper._backfill_agent_watermarks,
        "watchdog": lambda: watchdog._run_cycle_for_repo(repo),
    }[name]
    before = await _reads(repo, monkeypatch, step)
    assert before[0] > 0
    await _closed_teams(repo, range(1, 11))
    assert await _reads(repo, monkeypatch, step) == before


def _transcript(folder, cc_id: str, *lines: dict):
    path = folder / "projects" / "-work" / "sess-test" / "subagents" / f"agent-{cc_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    return path


async def test_a_transcript_without_a_result_is_read_again_only_once_it_changes(
    repo, reaper, config_folder, monkeypatch,
):
    read, measure = [], agent_context.measure
    monkeypatch.setattr(agent_context, "measure", lambda path: read.append(path) or measure(path))
    asked = {"type": "user", "message": {"role": "user", "content": "go"}}
    path = _transcript(config_folder, "quiet", asked)
    team = await repo.create_team(name="t", mode="coordinate")
    agent = await repo.create_agent(team_id=team.id, name="a", role="worker", source="hook",
                                    cc_tool_use_id="quiet", session_id="sess-test")
    # A failed read looks the same as no usage line: a few attempts, then none.
    for _ in range(usage_remeasure.REMEASURE_MAX_FAILURES + 3):
        await reaper._backfill_agent_watermarks()
    assert len(read) == usage_remeasure.REMEASURE_MAX_FAILURES
    assert (await repo.get_agent(agent.id)).transcript_path == str(path)

    path = _transcript(config_folder, "quiet", asked, {"type": "assistant", "message": {
        "role": "assistant", "model": "claude-fixture", "usage": {
            "input_tokens": 1000, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
            "output_tokens": 5}}})
    for _ in range(3):
        await reaper._backfill_agent_watermarks()
    assert len(read) == usage_remeasure.REMEASURE_MAX_FAILURES + 1
    assert (await repo.get_agent(agent.id)).ctx_tokens == 1005


async def test_a_codex_log_is_never_read_for_a_context_watermark(repo, reaper, tmp_path, monkeypatch):
    """No reader of CC transcripts gets one from it; those rows used to fill the round's reads for good."""
    monkeypatch.setattr(agent_context, "measure", lambda path: pytest.fail(f"read {path}"))
    log = tmp_path / "rollout-thread.jsonl"
    log.write_text("{}\n")
    team = await repo.create_team(name="t", mode="coordinate")
    await repo.create_agent(team_id=team.id, name="a", role="leader", source="hook", harness="codex",
                            cc_tool_use_id="thread", session_id="thread", transcript_path=str(log))
    await reaper._backfill_agent_watermarks()


async def test_a_meeting_is_judged_by_its_last_message_however_many_it_has(repo, reaper):
    long_ago = utc_now() - timedelta(days=2)
    team = await repo.create_team(name="t", mode="coordinate")
    talking, silent = [await repo.create_meeting(team_id=team.id, topic=topic, participants=["a"])
                       for topic in ("talking", "silent")]
    async with get_session(repo._db_url) as session:
        for meeting, last in ((talking, utc_now()), (silent, long_ago)):
            session.add_all(MeetingMessageModel(
                id=f"{meeting.topic}-{number}", meeting_id=meeting.id, agent_id="a", agent_name="a", content="hi",
                timestamp=last if number == 120 else long_ago) for number in range(121))
    await reaper._check_meeting_expiry(utc_now())
    async with get_session(repo._db_url) as session:
        status = dict((await session.execute(select(MeetingModel.topic, MeetingModel.status))).all())
    assert status == {"talking": "active", "silent": "concluded"}


async def test_a_container_taken_up_while_the_purge_looks_at_files_is_kept(repo, monkeypatch):
    """The files are looked at outside the write lock; what is deleted is asked again under it."""
    teams = {}
    for name in ("session-00000001", "session-00000002"):
        team = teams[name] = await repo.create_team(name=name, mode="coordinate", config=dict(CONTAINER))
        async with get_session(repo._db_url) as session:
            row = await session.get(TeamModel, team.id)
            row.status, row.created_at, row.updated_at = "completed", *[utc_now() - timedelta(days=20)] * 2
    look = repo._without_unharvested_transcripts

    async def then_taken_up(spent):
        due = await look(spent)
        await repo.create_agent(team_id=teams["session-00000001"].id, name="back", role="worker", source="hook")
        agent = (await repo.list_agents(teams["session-00000001"].id))[0]
        await repo.update_agent(agent.id, status=AgentStatus.BUSY)
        return due

    monkeypatch.setattr(repo, "_without_unharvested_transcripts", then_taken_up)
    purged = await repo.purge_stale_session_containers(retention_days=7, limit=20)
    assert [row["name"] for row in purged] == ["session-00000002"]
    assert await repo.get_team(teams["session-00000001"].id) is not None
    assert await repo.get_team(teams["session-00000002"].id) is None
