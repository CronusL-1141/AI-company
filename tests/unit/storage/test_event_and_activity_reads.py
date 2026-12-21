"""What the event list, the meeting list and the activity statistics return, read back from the database."""

from __future__ import annotations

import random
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from aiteam.storage import repository
from aiteam.storage.connection import close_db, get_session
from aiteam.storage.models import TeamModel
from aiteam.storage.repository import StorageRepository
from aiteam.types import MeetingStatus, TeamStatus
from tests.unit._sent_sql import sent_statements

START = datetime(2026, 9, 1, tzinfo=UTC)


@pytest.fixture
async def repo(tmp_path, migrated_db):
    repo = StorageRepository(db_url=migrated_db(tmp_path / 'reads.sqlite'))
    await repo.init_db()
    yield repo
    await close_db()


async def _events(repo, *types: str, **kwargs) -> None:
    for minute, event_type in enumerate(types):
        at = START + timedelta(minutes=minute)
        await repo.create_event(event_type, "source", {"n": minute}, timestamp=at, **kwargs)


def _numbers(events) -> list[int]:
    return [event.data["n"] for event in events]


async def test_a_type_prefix_merges_its_types_newest_first(repo):
    await _events(repo, "task.created", "cc.tool_use", "task.failed", "task.created", "team.created", "task.failed")
    assert _numbers(await repo.list_events(type_prefix="task.")) == [5, 3, 2, 0]
    assert _numbers(await repo.list_events(type_prefix="task.", limit=2)) == [5, 3]
    assert _numbers(await repo.list_events(type_prefix="task.fail")) == [5, 2]
    assert await repo.list_events(type_prefix="task_") == [], "a literal prefix, not a pattern"
    assert await repo.list_events(type_prefix="no.such.") == []


async def test_a_type_prefix_ignores_the_case_of_ascii_letters_as_like_does(repo):
    await _events(repo, "task.created", "cc.tool_use", "task.failed")
    assert _numbers(await repo.list_events(type_prefix="TASK.")) == [2, 0]
    assert _numbers(await repo.list_events(type_prefix="Task.F")) == [2]
    assert await repo.list_events(type_prefix="tas\u212a.") == [], "KELVIN SIGN lower-cases to k only in Unicode"
    assert await repo.list_events(event_type="Task.Failed") == [], "an exact type is exact"


async def test_each_type_brings_its_own_newest_in_the_order_asked(repo):
    """One limit over both types would let a burst of failures push the analyses out."""
    await _events(repo, "task.failure_analyzed", *["task.failed"] * 4, "cc.tool_use", "task.failure_analyzed")
    kinds = ["task.failure_analyzed", "task.failed"]
    assert _numbers(await repo.list_newest_of_each_type(kinds, limit=2)) == [6, 0, 4, 3]
    assert _numbers(await repo.list_newest_of_each_type(reversed(kinds), limit=1)) == [4, 6]
    assert _numbers(await repo.list_newest_of_each_type(["cc.tool_use", "cc.tool_use"], limit=9)) == [5], "listed once"
    assert await repo.list_newest_of_each_type(["Task.Failed"], limit=9) == []


@pytest.mark.parametrize("kind", ["events", "prefix", "each", "activities"])
async def test_rows_of_one_moment_are_listed_in_the_order_they_were_written(repo, kind):
    team = await repo.create_team("team", "coordinate")
    agents = [await repo.create_agent(team.id, name, "builder") for name in ("b", "a")]
    for number in range(6):
        await repo.create_event("task.failed", "source", {"n": number}, timestamp=START)
        await repo.create_activity(agents[number % 2].id, "s", f"Tool{number}", timestamp=START)
    listed = {
        "events": lambda: repo.list_events(limit=4),
        "prefix": lambda: repo.list_events(type_prefix="task.", limit=4),
        "each": lambda: repo.list_newest_of_each_type(["task.failed"], limit=4),
        "activities": lambda: repo.list_activities_by_team(team.id, limit=4),
    }[kind]
    rows = await listed()
    assert [getattr(row, "tool_name", None) or f"Tool{row.data['n']}" for row in rows] == [
        "Tool0", "Tool1", "Tool2", "Tool3"]


async def test_a_projects_events_take_the_same_parameters_however_many_teams_it_has(repo, tmp_path):
    """Once per team and per type, 3,500 teams under "task." came to 252,254 parameters;
    SQLite takes 32,766 where it is built with its default."""
    project = await repo.create_project("many", root_path="/fixture/many")
    few = await repo.create_project("few", root_path="/fixture/few")
    async with get_session(repo.db_url) as session:
        session.add_all(TeamModel(id=f"t{n}", name=f"team-{n}", mode="coordinate", project_id=project.id)
                        for n in range(3_500))
    await repo.create_team("only", "coordinate", project_id=few.id)
    await repo.create_event("task.failed", "team:t3499", {"n": 1}, timestamp=START)
    await repo.create_event("task.failed", "team:elsewhere", {"n": 2}, timestamp=START)

    with sent_statements(repo.db_url) as sent:
        for owner, numbers in ((project.id, [1]), (few.id, [])):
            assert _numbers(await repo.list_events(project_id=owner)) == numbers
            assert _numbers(await repo.list_events(project_id=owner, type_prefix="task.")) == numbers
            assert _numbers(await repo.list_newest_of_each_type(
                ["task.failed", "task.created"], limit=100, project_id=owner)) == numbers
        assert _numbers(await repo.list_events(team_ids=[f"t{n}" for n in range(3_500)], type_prefix="task.")) == [1]
    counts = [len(parameters) for _, parameters in sent]
    assert len(counts) == 7 and counts[:3] == counts[3:6]
    with closing(sqlite3.connect(tmp_path / "reads.sqlite")) as plain:
        plain.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 32_766)
        for statement, parameters in sent:
            plain.execute(statement, parameters).fetchall()


async def test_the_other_filters_apply_inside_every_type(repo):
    await _events(repo, "task.created", "task.failed", entity_id="mine")
    await _events(repo, "task.created", "task.failed", "task.failed", entity_id="other")
    assert _numbers(await repo.list_events(type_prefix="task.", entity_id="mine", limit=2)) == [1, 0]


async def test_teams_are_listed_by_project_and_status(repo):
    project = await repo.create_project("one", root_path="/fixture/one")
    running = await repo.create_team("running", "coordinate", project_id=project.id)
    done = await repo.create_team("done", "coordinate", project_id=project.id)
    await repo.update_team(done.id, status="completed")
    elsewhere = await repo.create_team("elsewhere", "coordinate")

    async def ids(**filters) -> set[str]:
        return {team.id for team in await repo.list_teams(**filters)}

    assert await ids() == {running.id, done.id, elsewhere.id}
    assert await ids(project_id=project.id) == {running.id, done.id}
    assert await ids(status=TeamStatus.ACTIVE) == {running.id, elsewhere.id}
    assert await ids(project_id=project.id, status=TeamStatus.ACTIVE) == {running.id}


async def test_meetings_of_every_team_are_paged_with_counts_by_status(repo):
    project = await repo.create_project("one", root_path="/fixture/one")
    mine = await repo.create_team("mine", "coordinate", project_id=project.id)
    other = await repo.create_team("other", "coordinate")
    meetings = [await repo.create_meeting(team.id, topic) for team, topic in (
        (mine, "first"), (other, "second"), (mine, "third"))]
    await repo.update_meeting(meetings[0].id, status=MeetingStatus.CONCLUDED.value)

    async def topics(**filters) -> tuple[list[str], dict[str, int]]:
        page, counts = await repo.list_meetings_page(**{"limit": 10, **filters})
        return [meeting.topic for meeting in page], counts

    assert await topics() == (["third", "second", "first"], {"active": 2, "concluded": 1})
    assert (await topics(limit=1, offset=1))[0] == ["second"]
    assert await topics(project_id=project.id) == (["third", "first"], {"active": 1, "concluded": 1})
    assert await topics(project_id=project.id, status=MeetingStatus.CONCLUDED) == (
        ["first"], {"active": 1, "concluded": 1})

    await repo.update_meeting(meetings[2].id, status=MeetingStatus.CONCLUDED.value)
    assert (await topics(limit=1))[0] == ["second"], "a meeting in progress is on the first page, however old"
    await repo.delete_team(other.id)
    assert await topics() == (["third", "first"], {"concluded": 2}), "a deleted team's meetings have no list"


async def test_utilization_counts_a_short_span_as_an_hour_and_ranks_by_count(repo):
    team = await repo.create_team("team", "coordinate")
    steady = await repo.create_agent(team.id, "steady", "builder")
    burst = await repo.create_agent(team.id, "burst", "builder")
    outsider = await repo.create_agent((await repo.create_team("other", "coordinate")).id, "outsider", "builder")
    for hour, tool in enumerate(["Read", "Bash", "Read", "Bash", "Read"]):
        await repo.create_activity(steady.id, "s", tool, timestamp=START + timedelta(hours=hour))
    for minute in range(3):
        await repo.create_activity(burst.id, "s", "Bash", timestamp=START + timedelta(minutes=minute))
    await repo.create_activity(outsider.id, "s", "Bash", timestamp=START)

    rows = await repo.get_agent_utilization(team_id=team.id)
    assert [(r["agent_name"], r["activity_count"], r["tools_used"], r["span_hours"], r["activities_per_hour"])
            for r in rows] == [("steady", 5, 2, 4.0, 1.25), ("burst", 3, 1, 1.0, 3.0)]
    assert rows[0]["first_active"] == START.isoformat()


async def test_the_densest_agents_are_the_first_by_rounded_rate_then_count(repo, monkeypatch):
    """SQL narrows the agents down; which are listed, and in what order, is decided on the
    figures the rows show. Rates here differ by less than they are rounded to, or not at all."""
    rng = random.Random(20261217)
    team = await repo.create_team("team", "coordinate")
    for number in range(60):
        agent = await repo.create_agent(team.id, f"agent-{number}", "builder")
        # 1.00 an hour in many ways: one call, several within the hour, or spread over as many hours.
        count = rng.choice([1, 1, 2, 3, 4])
        span = timedelta(hours=rng.choice([0, count, count, 2]), seconds=rng.choice([0, 0, 1, 17, -17, 40]),
                         microseconds=rng.randrange(3))
        for call in range(count):
            at = START + timedelta(days=number) + max(span, timedelta()) * call / max(count - 1, 1)
            await repo.create_activity(agent.id, "s", "Bash", timestamp=at)
    everyone = await repo.get_agent_utilization()
    ranked = sorted(everyone, key=lambda agent: agent["activities_per_hour"], reverse=True)
    assert len({agent["activities_per_hour"] for agent in ranked[:40]}) < 20, "many are equal"

    rows, utilization = [], repository._utilization  # noqa: SLF001
    monkeypatch.setattr(repository, "_utilization", lambda row: rows.append(row) or utilization(row))
    for limit in (1, 5, 20, 59, 60, 100):
        assert await repo.get_densest_agents(limit) == ranked[:limit], limit
    rows.clear()
    assert await repo.get_densest_agents(5, team_id=team.id) == ranked[:5]
    assert len(rows) < 30, "not every agent is read for five"
    assert await repo.get_densest_agents(5, team_id="other") == []


async def test_a_teams_activities_are_its_newest_whole_rows(repo):
    team = await repo.create_team("team", "coordinate")
    members = [await repo.create_agent(team.id, name, "builder") for name in ("one", "two")]
    outsider = await repo.create_agent((await repo.create_team("other", "coordinate")).id, "outsider", "builder")
    for minute in range(6):
        await repo.create_activity(members[minute % 2].id, "s", f"Tool{minute}", output_summary=f"output {minute}",
                                   timestamp=START + timedelta(minutes=minute))
    await repo.create_activity(outsider.id, "s", "Foreign", timestamp=START + timedelta(hours=1))

    rows = await repo.list_activities_by_team(team.id, limit=3)
    assert [(r.tool_name, r.output_summary) for r in rows] == [
        ("Tool5", "output 5"), ("Tool4", "output 4"), ("Tool3", "output 3")]
    assert [r.tool_name for r in await repo.list_activities_by_team(team.id, agent_id=members[0].id)] == [
        "Tool4", "Tool2", "Tool0"]
    assert await repo.list_activities_by_team(team.id, agent_id=outsider.id) == []
