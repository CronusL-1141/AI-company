"""A sub-agent's compaction reaches OS under its session's id; ``agent_id`` keeps it off the session's account.

The three events end to end: tests/integration/test_subagent_compaction.py.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from testlib import use_home

from aiteam.api import cc_turns
from aiteam.api.event_bus import EventBus
from aiteam.api.hook_translator import HookTranslator
from aiteam.hooks import user_notice
from aiteam.services.execution_lanes import LaneQuery, session_lanes
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository
from aiteam.types import EventType, LaneKind, LaneMarkerKind
from tests.unit.hooks._notice_fakes import hook_env, run_hook

SESSION = "80d0cc5e-186a-4948-9e99-39ecfcf17730"
BY_SUB_AGENT = {"agent_id": "a5d1f1e8663e64eaa", "agent_type": "builder"}
# A main session started as `claude --agent builder` names a type and no id.
BY_THE_SESSION = [pytest.param({}, id="session"), pytest.param({"agent_type": "builder"}, id="session-of-a-type")]


# --------------------------------------------------------------------------- the session record and the offline trace


async def _posted(payload: dict) -> None:
    """As Claude Code posts it now."""
    await cc_turns.answer(payload, json.dumps(payload).encode(), None, None)


async def _by_process(payload: dict) -> None:
    """As a session opened before the update runs it."""
    done = await asyncio.to_thread(run_hook, "pre_compact_save.py", payload, hook_env(Path.home()))
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")


ENTRIES = [pytest.param(_posted, id="posted"), pytest.param(_by_process, id="process")]


@pytest.fixture
def data_dir(tmp_path, monkeypatch) -> Path:
    """The data directory of a session whose first context holds its brief."""
    use_home(monkeypatch, tmp_path)
    folder = tmp_path / ".aiteam"
    folder.mkdir()
    opening = user_notice.begin_start("cc", SESSION, "startup")
    assert opening.record is not None
    return folder


def _generation() -> int:
    return int(user_notice.context_gen("cc", SESSION).split(":")[0])


async def _compact(deliver, whose: dict) -> None:
    for event in ("PreCompact", "PostCompact"):
        await deliver({"hook_event_name": event, "session_id": SESSION, "transcript_path": "/s.jsonl",
                       "trigger": "auto", **whose})


@pytest.mark.parametrize("deliver", ENTRIES)
async def test_a_sub_agents_compaction_leaves_the_session_record(data_dir, deliver):
    [record] = (data_dir / "brief-state").iterdir()
    before = record.read_bytes()
    await _compact(deliver, BY_SUB_AGENT)
    assert record.read_bytes() == before


@pytest.mark.parametrize("whose", BY_THE_SESSION)
@pytest.mark.parametrize("deliver", ENTRIES)
async def test_the_sessions_own_compaction_opens_its_next_context(data_dir, deliver, whose):
    before = _generation()
    await _compact(deliver, whose)
    assert _generation() == before + 1


@pytest.mark.parametrize("whose", [pytest.param(BY_SUB_AGENT, id="sub-agent"), *BY_THE_SESSION])
async def test_both_entries_leave_the_same_line(data_dir, whose):
    """compact-events.jsonl says whose compaction it was, and names no agent for the session's own."""
    for deliver in (_posted, _by_process):
        await _compact(deliver, whose)
    posted, process = map(json.loads, (data_dir / "compact-events.jsonl").read_text(encoding="utf-8").splitlines())
    assert posted.pop("timestamp") and process.pop("timestamp")
    assert posted == process
    assert {key: value for key, value in posted.items() if key == "agent_id"} == {
        key: value for key, value in whose.items() if key == "agent_id"}


# --------------------------------------------------------------------------- the leader's row, its team and its lane


@pytest.fixture
async def repo(tmp_path, migrated_db):
    """A database file: usage is measured in a background job next to the events."""
    repository = StorageRepository(db_url=migrated_db(tmp_path / "compaction.sqlite"))
    await repository.init_db()
    yield repository
    await close_db()


@pytest.fixture
async def session(repo, tmp_path):
    """(translator, the session's payload fields): a session at work in one project, a sub-agent in another."""
    for name in ("one", "other"):
        (tmp_path / name).mkdir()
        await repo.create_project(name, root_path=str(tmp_path / name))
    transcript = tmp_path / f"{SESSION}.jsonl"
    usage = {"input_tokens": 11, "output_tokens": 22}
    transcript.write_text(json.dumps({
        "type": "assistant", "requestId": "r", "message": {"role": "assistant", "model": "m", "usage": usage}}) + "\n",
        encoding="utf-8")
    translator = HookTranslator(repo=repo, event_bus=EventBus(repo=repo))
    fields = {"session_id": SESSION, "transcript_path": str(transcript)}
    await translator.handle_event({**fields, "hook_event_name": "UserPromptSubmit", "cwd": str(tmp_path / "one")})
    await translator.handle_event({**fields, "hook_event_name": "PreToolUse", "tool_name": "Read",
                                   "tool_use_id": "toolu_1", "tool_input": {}, "cwd": str(tmp_path / "one")})
    await translator.drain()
    return translator, fields


async def _rows(repo) -> tuple[list, list]:
    return await repo.find_agents_by_session(SESSION), await repo.list_teams()


async def _compacted(translator, fields: dict, cwd: Path, **whose: str) -> list[dict]:
    results = [
        await translator.handle_event({**fields, "hook_event_name": "SessionStart", "source": "compact",
                                       "cwd": str(cwd), **whose}),
        await translator.handle_event({**fields, "hook_event_name": "PostCompact", "trigger": "auto",
                                       "compact_summary": "xyz", "cwd": str(cwd), **whose})]
    await translator.drain()
    return results


async def test_a_sub_agents_compaction_touches_neither_leader_nor_team_nor_usage(repo, session, tmp_path):
    translator, fields = session
    agents, teams = await _rows(repo)
    [leader] = agents
    assert leader.role == "leader" and leader.tokens_measured_at is None
    await repo.update_agent(leader.id, status="waiting")
    await repo.update_team(teams[0].id, status="completed")
    before = await _rows(repo)

    started, finished = await _compacted(translator, fields, tmp_path / "other", **BY_SUB_AGENT)

    assert await _rows(repo) == before
    assert started == {"status": "recorded", "agent_id": BY_SUB_AGENT["agent_id"]}
    assert (finished["leader_usage"], finished["leader_usage_skip"]) == (None, "sub-agent")
    for kind in (EventType.CC_SESSION_START, EventType.SESSION_COMPACT_COMPLETED):
        [event] = await repo.list_events(event_type=kind.value)
        assert event.data["agent_id"] == BY_SUB_AGENT["agent_id"]

    # The session's own compaction still wakes its leader and its team, and is measured.
    await _compacted(translator, fields, tmp_path / "one")
    [leader], [team] = await _rows(repo)
    assert (leader.status, team.status) == ("busy", "active") and leader.tokens_measured_at is not None


async def test_a_sub_agents_compaction_before_the_session_has_a_leader_makes_none(repo, session, tmp_path):
    translator, fields = session
    await translator.handle_event({**fields, "session_id": "unseen", "hook_event_name": "SessionStart",
                                   "source": "compact", "cwd": str(tmp_path / "other"), **BY_SUB_AGENT})
    assert await repo.find_agents_by_session("unseen") == []


@pytest.mark.parametrize(("whose", "marked"), [pytest.param(BY_SUB_AGENT, 0, id="sub-agent"),
                                               *(pytest.param(*case.values, 1, id=case.id) for case in BY_THE_SESSION)])
async def test_the_leaders_lane_marks_the_compactions_of_its_own_context(repo, session, tmp_path, whose, marked):
    translator, fields = session
    await _compacted(translator, fields, tmp_path / "one", **whose)
    [event] = await repo.list_events(event_type=EventType.SESSION_COMPACT_COMPLETED.value)
    assert ("agent_id" in event.data) is not bool(marked)
    lanes = await session_lanes(repo.db_url, LaneQuery(session_id=SESSION, limit=10))
    [leader] = [lane for lane in lanes.lanes if lane.kind is LaneKind.LEADER]
    assert [marker.kind for marker in leader.markers].count(LaneMarkerKind.COMPACT) == marked
