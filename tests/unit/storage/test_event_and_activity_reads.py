"""What the event list, the meeting list and the activity statistics return, read back from the database."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository
from aiteam.types import MeetingStatus, TeamStatus

START = datetime(2026, 9, 1, tzinfo=UTC)


@pytest.fixture
async def repo(tmp_path):
    repo = StorageRepository(db_url=f"sqlite+aiosqlite:///{tmp_path / 'reads.sqlite'}")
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


async def test_several_types_are_one_list_and_yield_to_the_narrower_filters(repo):
    await _events(repo, "task.created", "task.failed", "cc.tool_use", "task.failure_analyzed")
    failures = ["task.failed", "task.failure_analyzed"]
    assert _numbers(await repo.list_events(event_types=failures)) == [3, 1]
    assert _numbers(await repo.list_events(event_types=failures, limit=1)) == [3]
    assert _numbers(await repo.list_events(event_types=[*failures, *failures])) == [3, 1], "named twice, listed once"
    assert _numbers(await repo.list_events(event_types=failures, event_type="cc.tool_use")) == [2]
    assert _numbers(await repo.list_events(event_types=failures, type_prefix="cc.")) == [2]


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


async def test_utilization_counts_a_short_span_as_an_hour_and_ranks_by_count_or_density(repo):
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
    assert [r["agent_name"] for r in await repo.get_agent_utilization(limit=1)] == ["steady"]
    assert [r["agent_name"] for r in await repo.get_agent_utilization(limit=1, by_rate=True)] == ["burst"]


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
