"""The time-bucketed usage ledger written by the live capture (docs/usage-overview-design.md §7 step 2).

Every case goes through a production entry: the hook route (``POST /api/hooks/event``,
real middleware and HookTranslator over a temporary SQLite file) for the main session
and SubagentStop, and the reaper's re-measure cycle (its real parse child) for rows
SubagentStop missed. Assertions read the SQLite file directly, across the persistence
boundary. What they pin:

* the buckets of a source add up to its agents row, layer by layer;
* repeating a capture ten times, or after a restart (a new translator, whose cursor
  starts from nothing), changes no row, not even ``measured_at``;
* a streamed reply whose last line comes in a later capture counts once;
* the three capture entries settle Claude API equivalents under the measured usage keys;
* rows stay when the transcript is gone;
* a project change relabels every row of the source;
* a price published after a source ended reaches its unpriced quarters, read once per
  price period, and changes nothing else.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import pytest_asyncio

from aiteam.api import agent_context, debug_log, deps, middleware
from aiteam.api import app as app_module
from aiteam.api import event_bus as event_bus_module
from aiteam.api.event_bus import EventBus
from aiteam.api.hook_translator import HookTranslator
from aiteam.api.routes import hooks
from aiteam.api.state_reaper import StateReaper
from aiteam.api.ws.manager import ConnectionManager
from aiteam.clock import utc_now
from aiteam.services import claude_pricing
from aiteam.services.token_attribution import TranscriptUsageCursor
from aiteam.storage.connection import get_engine
from aiteam.storage.repository import StorageRepository
from aiteam.types import TOKEN_LAYERS
from aiteam.usage_tally import bucket_epoch

T0 = datetime(2026, 11, 20, 18, 0, tzinfo=UTC)
SONNET_CHANGE = datetime(2026, 10, 7, tzinfo=UTC)
OPUS = "claude-opus-5-5"
SONNET = "claude-sonnet-5-5"
COLUMNS = ("source_id", "bucket_epoch", "model", "service_tier", *TOKEN_LAYERS, "requests",
           "harness", "project_id", "origin_node", "measured_at")


def assistant(req: str, minute: float, *, out: int, inp: int = 3, cc: int = 50, cr: int = 900,
              model: str = "claude-test-1", start: datetime = T0) -> dict:
    return {
        "type": "assistant", "requestId": req,
        "timestamp": (start + timedelta(minutes=minute)).isoformat().replace("+00:00", "Z"),
        "message": {"role": "assistant", "model": model, "usage": {
            "input_tokens": inp, "output_tokens": out, "cache_creation_input_tokens": cc,
            "cache_read_input_tokens": cr, "service_tier": "standard",
        }},
    }


def claude_request(
    req: str, minute: float, *, out: int, model: str = OPUS, speed: str = "standard",
    start: datetime = T0,
) -> dict:
    row = assistant(req, minute, out=out, model=model, start=start)
    row["message"]["usage"].update(
        speed=speed,
        cache_creation={"ephemeral_5m_input_tokens": 20, "ephemeral_1h_input_tokens": 30},
    )
    return row


def append(path: Path, *rows: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.writelines(json.dumps(row) + "\n" for row in rows)
    return path


def epoch(minute: float) -> int:
    return bucket_epoch((T0 + timedelta(minutes=minute)).timestamp())


def bucket_rows(database: Path, source_id: str) -> list[tuple]:
    with sqlite3.connect(database) as conn:
        return conn.execute(
            f"SELECT {', '.join(COLUMNS)} FROM usage_time_buckets WHERE source_id = ? "
            "ORDER BY bucket_epoch, model, service_tier", (source_id,),
        ).fetchall()


def amount_rows(database: Path, source_id: str) -> list[tuple]:
    with sqlite3.connect(database) as conn:
        return conn.execute(
            "SELECT source_id, bucket_epoch, model, service_tier, "
            "amount_pico_usd, priced_requests, assumed_tier_requests, origin_node "
            "FROM pricing_usage_buckets WHERE source_id = ? "
            "ORDER BY bucket_epoch, model, service_tier", (source_id,),
        ).fetchall()


def assert_amounts(database: Path, source_id: str, expected: dict[tuple, tuple]) -> None:
    """Expected (requests, amount_pico_usd, priced_requests) under each measured key."""
    usage = {row[1:4]: (row[8], row[11]) for row in bucket_rows(database, source_id)}
    amounts = {row[1:4]: row[4:] for row in amount_rows(database, source_id)}
    assert amounts.keys() == usage.keys() == expected.keys()
    assert {
        key: (requests, *amounts[key]) for key, (requests, _) in usage.items()
    } == {
        key: (*values, 0, usage[key][1]) for key, values in expected.items()
    }


def facts(rows: list[tuple]) -> dict[int, tuple]:
    """bucket_epoch -> (four layers, requests) for single-model rows."""
    return {row[1]: row[4:9] for row in rows}


def row_layers(database: Path, agent_id: str) -> tuple:
    with sqlite3.connect(database) as conn:
        return conn.execute(
            f"SELECT {', '.join(TOKEN_LAYERS)} FROM agents WHERE id = ?", (agent_id,),
        ).fetchone()


def assert_adds_up(database: Path, agent_id: str) -> None:
    rows = bucket_rows(database, agent_id)
    assert rows, "no buckets"
    sums = tuple(sum(row[4 + i] for row in rows) for i in range(len(TOKEN_LAYERS)))
    assert sums == row_layers(database, agent_id)


class Stack:
    """The production HTTP stack over one SQLite file; ``restart`` swaps in a fresh translator."""

    def __init__(self, app, repo: StorageRepository, database: Path) -> None:
        self.app, self.repo, self.database = app, repo, database
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1")
        self.translator: HookTranslator | None = None
        self.restart()

    def restart(self) -> None:
        """What a process restart does to the capture: every in-memory cursor and throttle is new."""
        bus = EventBus(repo=self.repo)
        self.translator = HookTranslator(repo=self.repo, event_bus=bus)
        self.app.dependency_overrides.update({
            deps.get_repository: lambda: self.repo,
            deps.get_event_bus: lambda: bus,
            deps.get_hook_translator: lambda: self.translator,
        })

    async def post(self, **payload) -> None:
        response = await self.client.post("/api/hooks/event", json=payload)
        assert response.status_code == 200, response.text
        assert await self.translator.drain(timeout=30)


@pytest_asyncio.fixture
async def stack(tmp_path, monkeypatch, migrated_db):
    monkeypatch.setattr(debug_log, "setup_debug_log", lambda: None)
    monkeypatch.setattr(app_module, "_get_mcp_http_app", lambda: None)
    monkeypatch.setattr(event_bus_module, "ws_manager", ConnectionManager())
    monkeypatch.setattr(event_bus_module.cfg, "SLACK_WEBHOOK_URL", "")
    monkeypatch.setattr(middleware, "_slow_hook_log", middleware._SlowHookLog())
    monkeypatch.delenv(hooks.HOOK_RAW_DUMP_ENV, raising=False)
    database = tmp_path / "buckets.sqlite"
    url = migrated_db(database)
    repo = StorageRepository(db_url=url)
    await repo.init_db()
    app = app_module.create_app()
    built = Stack(app, repo, database)
    monkeypatch.setattr(deps, "_repository", repo)
    try:
        yield built
    finally:
        await built.translator.drain(timeout=10)
        await built.client.aclose()
        app.dependency_overrides.clear()
        await get_engine(url).dispose()


async def leader(repo: StorageRepository, session_id: str, *, project_id: str | None = "proj-a"):
    agent = await repo.create_agent(team_id="team-leader", name="Leader", role="leader", source="hook",
                                    session_id=session_id)
    await repo.update_agent(agent.id, status="busy", project_id=project_id)
    return agent


def main_session(tmp_path: Path, session_id: str) -> Path:
    return append(
        tmp_path / f"{session_id}.jsonl",
        {"type": "user", "message": {"role": "user", "content": "go"}},
        assistant("req_a", 2, out=5),
        assistant("req_a", 2.2, out=120),  # streamed: the later snapshot replaces the first
        assistant("req_b", 9, out=300),
        assistant("req_c", 17, out=40),
    )


def capture(session_id: str, transcript: Path, event: str = "Stop") -> dict:
    return {"hook_event_name": event, "session_id": session_id, "transcript_path": str(transcript),
            "cwd": str(transcript.parent)}


# ------------------------------------------------------------------ main session


@pytest.mark.asyncio
async def test_main_session_capture_writes_buckets_that_add_up_to_the_row(stack, tmp_path):
    row = await leader(stack.repo, "sess-buckets")
    transcript = main_session(tmp_path, "sess-buckets")

    await stack.post(**capture("sess-buckets", transcript))

    rows = bucket_rows(stack.database, row.id)
    assert facts(rows) == {epoch(0): (6, 420, 100, 1800, 2), epoch(15): (3, 40, 50, 900, 1)}
    assert {(r[2], r[3], r[9], r[10], r[11]) for r in rows} == {
        ("claude-test-1", "standard", "claude-code", "proj-a", ""),
    }
    assert_adds_up(stack.database, row.id)


@pytest.mark.asyncio
async def test_repeated_and_restarted_captures_change_no_row(stack, tmp_path):
    row = await leader(stack.repo, "sess-repeat")
    transcript = main_session(tmp_path, "sess-repeat")
    await stack.post(**capture("sess-repeat", transcript))
    first = bucket_rows(stack.database, row.id)
    assert first

    for i in range(10):
        await stack.post(**capture("sess-repeat", transcript, ("SessionEnd", "PostCompact")[i % 2]))
    assert bucket_rows(stack.database, row.id) == first  # measured_at included

    stack.restart()  # the new cursor parses the whole file from the start
    await stack.post(**capture("sess-repeat", transcript, "SessionStart"))
    assert bucket_rows(stack.database, row.id) == first
    assert_adds_up(stack.database, row.id)


@pytest.mark.asyncio
async def test_a_reply_finished_in_a_later_capture_counts_once(stack, tmp_path):
    row = await leader(stack.repo, "sess-stream")
    transcript = append(tmp_path / "sess-stream.jsonl", assistant("req_x", 14.9, out=3))
    await stack.post(**capture("sess-stream", transcript))
    assert facts(bucket_rows(stack.database, row.id)) == {epoch(0): (3, 3, 50, 900, 1)}

    # The reply's last line is written after that capture, stamped in the next bucket.
    append(transcript, assistant("req_x", 15.2, out=777), assistant("req_y", 16, out=8))
    await stack.post(**capture("sess-stream", transcript, "PostCompact"))

    assert facts(bucket_rows(stack.database, row.id)) == {
        epoch(0): (3, 777, 50, 900, 1),
        epoch(15): (3, 8, 50, 900, 1),
    }
    assert_adds_up(stack.database, row.id)


@pytest.mark.asyncio
async def test_main_capture_prices_the_final_snapshot_at_the_request_date(stack, tmp_path):
    # Given an assistant reply whose first snapshot is before the Sonnet cache-read price cut.
    session_id = "sess-claude-priced"
    row = await leader(stack.repo, session_id)
    new_bucket = int(SONNET_CHANGE.timestamp())
    old_bucket = new_bucket - 900
    old_cell = (old_bucket, SONNET, "standard")
    new_cell = (new_bucket, SONNET, "standard")
    transcript = append(
        tmp_path / f"{session_id}.jsonl", claude_request("stream", -0.1, out=3, model=SONNET, start=SONNET_CHANGE),
    )

    await stack.post(**capture(session_id, transcript))
    assert_amounts(stack.database, row.id, {old_cell: (1, 386_000_000, 1)})

    # When the stream ends across the boundary and another call uses the old rate.
    relay = claude_request("relay-request", 0, out=10, model=SONNET, start=SONNET_CHANGE)
    relay["message"]["provider"] = "third-party-relay"
    append(
        transcript,
        claude_request("before", -0.05, out=8, model=SONNET, start=SONNET_CHANGE),
        claude_request("stream", 0, out=777, model=SONNET, start=SONNET_CHANGE),
        relay,
        claude_request("unsupported-speed", 0, out=12, model=SONNET, speed="fast", start=SONNET_CHANGE),
        claude_request("unverified-model", 0, out=13, model="claude-opus-5.5", start=SONNET_CHANGE),
    )
    await stack.post(**capture(session_id, transcript, "PostCompact"))

    # Then keep the stream in its original quarter, adding 8,126M + 436M picos there.
    assert_amounts(stack.database, row.id, {
        old_cell: (2, 8_562_000_000, 2),
        new_cell: (2, 366_000_000, 1),  # Only the relay's recognized standard-speed request has a rate.
        (new_bucket, "claude-opus-5.5", "standard"): (1, None, 0),
    })
    assert_adds_up(stack.database, row.id)
    settled = (bucket_rows(stack.database, row.id), amount_rows(stack.database, row.id))

    stack.restart()
    await stack.post(**capture(session_id, transcript, "SessionStart"))
    assert (bucket_rows(stack.database, row.id), amount_rows(stack.database, row.id)) == settled


@pytest.mark.asyncio
async def test_rows_stay_when_the_transcript_is_gone(stack, tmp_path):
    row = await leader(stack.repo, "sess-gone")
    transcript = main_session(tmp_path, "sess-gone")
    await stack.post(**capture("sess-gone", transcript))
    kept = bucket_rows(stack.database, row.id)

    transcript.unlink()
    await stack.post(**capture("sess-gone", transcript, "SessionEnd"))
    stack.restart()
    await stack.post(**capture("sess-gone", transcript, "SessionStart"))

    assert bucket_rows(stack.database, row.id) == kept


@pytest.mark.asyncio
async def test_a_project_change_relabels_every_row_of_the_source(stack, tmp_path):
    row = await leader(stack.repo, "sess-move")
    transcript = main_session(tmp_path, "sess-move")
    await stack.post(**capture("sess-move", transcript))
    await stack.repo.update_agent(row.id, project_id="proj-b")

    append(transcript, assistant("req_d", 40, out=1))
    await stack.post(**capture("sess-move", transcript, "SessionEnd"))

    rows = bucket_rows(stack.database, row.id)
    assert len(rows) == 3 and {r[10] for r in rows} == {"proj-b"}


# ------------------------------------------------------------------ sub-agents


@pytest.mark.asyncio
async def test_subagent_stop_writes_the_sub_agents_buckets(stack, tmp_path):
    team = await stack.repo.create_team(name="team-sub", mode="coordinate")
    agent = await stack.repo.create_agent(team_id=team.id, name="worker", role="worker", source="hook",
                                          session_id="sess-parent", cc_tool_use_id="cc-sub-1")
    await stack.repo.update_agent(agent.id, project_id="proj-a")
    transcript = append(
        tmp_path / "sess-parent" / "subagents" / "agent-cc-sub-1.jsonl",
        claude_request("s1", 1, out=10), claude_request("s2", 20, out=20), claude_request("s2", 20.1, out=25),
    )
    event = dict(hook_event_name="SubagentStop", session_id="sess-parent", agent_id="cc-sub-1",
                 agent_type="worker", agent_transcript_path=str(transcript), cwd=str(tmp_path))

    await stack.post(**event)

    usage = bucket_rows(stack.database, agent.id)
    assert facts(usage) == {
        epoch(0): (3, 10, 50, 900, 1),
        epoch(15): (3, 25, 50, 900, 1),
    }
    assert_adds_up(stack.database, agent.id)
    assert_amounts(stack.database, agent.id, {
        (epoch(0), OPUS, "standard"): (1, 732_000_000, 1),
        (epoch(15), OPUS, "standard"): (1, 1_032_000_000, 1),
    })
    amounts = amount_rows(stack.database, agent.id)
    await stack.post(**event)
    assert (bucket_rows(stack.database, agent.id), amount_rows(stack.database, agent.id)) == (usage, amounts)


@pytest.fixture()
def projects(tmp_path, monkeypatch):
    base = tmp_path / "projects"
    base.mkdir()
    monkeypatch.setattr(agent_context, "_projects_dir", lambda: base)
    return base


async def offline_subagent(repo, projects: Path, cc_id: str):
    team = await repo.create_team(name=f"team-{cc_id}", mode="coordinate")
    path = append(projects / "-work" / "sess-r" / "subagents" / f"agent-{cc_id}.jsonl",
                  claude_request("r1", 1, out=10), claude_request("r2", 31, out=30))
    old = (utc_now() - timedelta(minutes=5)).timestamp()
    os.utime(path, (old, old))
    agent = await repo.create_agent(team_id=team.id, name=cc_id, role="worker", source="hook",
                                    session_id="sess-r", cc_tool_use_id=cc_id, transcript_path=str(path))
    await repo.update_agent(agent.id, status="offline", last_active_at=utc_now() - timedelta(hours=1),
                            project_id="proj-r")
    return agent


async def reaper_cycle(reaper: StateReaper, repo) -> None:
    await reaper._remeasure_usage(repo)
    if reaper._usage_batch is not None:
        await asyncio.wait({reaper._usage_batch[1]}, timeout=120)


@pytest.mark.asyncio
async def test_the_reapers_re_measure_writes_buckets_with_the_row(stack, projects):
    agent = await offline_subagent(stack.repo, projects, "cc-missed")
    reaper = StateReaper(stack.repo, EventBus(repo=stack.repo))
    try:
        await reaper_cycle(reaper, stack.repo)  # picks the row; its child parses
        await reaper_cycle(reaper, stack.repo)  # lands the result
    finally:
        await reaper.stop()

    assert facts(bucket_rows(stack.database, agent.id)) == {
        epoch(0): (3, 10, 50, 900, 1),
        epoch(30): (3, 30, 50, 900, 1),
    }
    assert {r[10] for r in bucket_rows(stack.database, agent.id)} == {"proj-r"}
    assert_adds_up(stack.database, agent.id)
    assert_amounts(stack.database, agent.id, {
        (epoch(0), OPUS, "standard"): (1, 732_000_000, 1),
        (epoch(30), OPUS, "standard"): (1, 1_132_000_000, 1),
    })
    settled = (bucket_rows(stack.database, agent.id), amount_rows(stack.database, agent.id))
    restarted = StateReaper(stack.repo, EventBus(repo=stack.repo))
    try:
        await reaper_cycle(restarted, stack.repo)
        await reaper_cycle(restarted, stack.repo)
    finally:
        await restarted.stop()
    assert (bucket_rows(stack.database, agent.id), amount_rows(stack.database, agent.id)) == settled


@pytest.mark.asyncio
async def test_a_re_measure_the_row_outran_writes_no_buckets(stack, projects):
    agent = await offline_subagent(stack.repo, projects, "cc-raced")
    reaper = StateReaper(stack.repo, EventBus(repo=stack.repo))
    try:
        await reaper_cycle(reaper, stack.repo)
        # A newer measurement lands before the reaper's result: the guarded write drops it.
        await stack.repo.update_agent(agent.id, tokens_measured_at=utc_now())
        await reaper_cycle(reaper, stack.repo)
    finally:
        await reaper.stop()

    assert bucket_rows(stack.database, agent.id) == []
    assert amount_rows(stack.database, agent.id) == []


# ------------------------------------------------------------------ prices published after the usage

NEW = "claude-newborn-9"  # no price table names it until a test publishes one


@pytest.fixture()
def prices(stack, monkeypatch):
    """Publish a price period now, beside the test's database: the parse child reads the same folder."""
    monkeypatch.setenv("AITEAM_DB_PATH", str(stack.database))
    records = claude_pricing.bundled_catalog().model_dump(mode="json")["records"]
    template = next(row for row in records if row["model"] == OPUS and row["speed"] == "standard")

    def publish(*models: str, speeds: tuple[str, ...] = ("standard",), rates: dict | None = None) -> None:
        catalog = claude_pricing.bundled_catalog().model_dump(mode="json")
        catalog["version"] = f"test-{len(list(stack.database.parent.glob('pricing/claude/*.json')))}"
        catalog["records"] += [
            {**template, "model": model, "speed": speed, "rates": {**template["rates"], **(rates or {})}}
            for model in models for speed in speeds
        ]
        claude_pricing.save_catalog(claude_pricing.parse_catalog(json.dumps(catalog)), clock=utc_now)

    return publish


async def ended(stack: Stack, agent, transcript: Path, *, minutes_ago: float = 60) -> None:
    """The source stopped this long ago: its row offline, its file quiet since."""
    moment = utc_now() - timedelta(minutes=minutes_ago)
    os.utime(transcript, (moment.timestamp(), moment.timestamp()))
    await stack.repo.update_agent(agent.id, status="offline", last_active_at=moment)


async def ended_main(stack: Stack, tmp_path: Path, session_id: str, *lines: dict):
    row = await leader(stack.repo, session_id)
    transcript = append(tmp_path / f"{session_id}.jsonl", *lines)
    await stack.post(**capture(session_id, transcript, "SessionEnd"))
    await ended(stack, row, transcript)
    return row, transcript


async def ended_subagent(stack: Stack, tmp_path: Path, cc_id: str, *lines: dict):
    team = await stack.repo.create_team(name=f"team-{cc_id}", mode="coordinate")
    row = await stack.repo.create_agent(team_id=team.id, name=cc_id, role="worker", source="hook",
                                        session_id="sess-parent", cc_tool_use_id=cc_id)
    transcript = append(tmp_path / "sess-parent" / "subagents" / f"agent-{cc_id}.jsonl", *lines)
    await stack.post(hook_event_name="SubagentStop", session_id="sess-parent", agent_id=cc_id, agent_type="worker",
                     agent_transcript_path=str(transcript), cwd=str(tmp_path))
    await ended(stack, row, transcript)
    return row, transcript


async def files_read(stack: Stack, *, cycles: int = 3) -> list[str]:
    """Run a new reaper's re-measure step ``cycles`` times; the transcripts its children were given."""
    reaper = StateReaper(stack.repo, EventBus(repo=stack.repo))
    read = []
    try:
        for _ in range(cycles):
            await reaper_cycle(reaper, stack.repo)
            if reaper._usage_batch is not None:
                read += [job.path for job in reaper._usage_batch[0]]
    finally:
        await reaper.stop()
    return read


def amounts(database: Path, source_id: str) -> dict[tuple[int, str], tuple]:
    return {(row[1], row[2]): row[4:6] for row in amount_rows(database, source_id)}


@pytest.mark.asyncio
async def test_a_price_published_after_the_work_ended_reaches_both_kinds_of_source(stack, tmp_path, prices):
    """The day a model is released: work that ended before the price table named it had no amount, ever."""
    lines = (claude_request("known", 1, out=10), claude_request("new-1", 2, out=10, model=NEW),
             claude_request("new-2", 20, out=20, model=NEW))
    main, main_file = await ended_main(stack, tmp_path, "sess-late", *lines)
    sub, sub_file = await ended_subagent(stack, tmp_path, "cc-late", *lines)
    unpriced = {(epoch(0), OPUS): (732_000_000, 1), (epoch(0), NEW): (None, 0), (epoch(15), NEW): (None, 0)}
    usage = {}
    for source in (main, sub):
        assert amounts(stack.database, source.id) == unpriced
        await stack.repo.update_agent(source.id, project_id="proj-moved")  # the quarters keep theirs
        usage[source.id] = (bucket_rows(stack.database, source.id), row_layers(stack.database, source.id))

    prices(NEW)
    assert sorted(await files_read(stack)) == sorted([str(main_file), str(sub_file)])

    for source in (main, sub):
        assert amounts(stack.database, source.id) == {
            (epoch(0), OPUS): (732_000_000, 1), (epoch(0), NEW): (732_000_000, 1), (epoch(15), NEW): (932_000_000, 1),
        }
        assert (bucket_rows(stack.database, source.id), row_layers(stack.database, source.id)) == usage[source.id]


@pytest.mark.asyncio
async def test_a_source_is_read_once_per_price_period_across_restarts(stack, tmp_path, prices):
    """What a period cannot price waits for the next one that covers more; a restart forgets nothing."""
    agent, transcript = await ended_subagent(
        stack, tmp_path, "cc-fast", claude_request("quick", 1, out=10, model=NEW, speed="fast"))
    prices("claude-someone-else")
    assert await files_read(stack) == []  # nothing about this model: not worth reading

    prices(NEW)
    assert await files_read(stack) == [str(transcript)]
    assert amounts(stack.database, agent.id) == {(epoch(0), NEW): (None, 0)}  # its fast mode has no price yet
    assert await files_read(stack) == []

    prices(NEW, rates={"output": "40"})  # another rate for what was covered already
    assert await files_read(stack) == []

    prices(NEW, speeds=("standard", "fast"))
    assert await files_read(stack) == [str(transcript)]
    assert amounts(stack.database, agent.id) == {(epoch(0), NEW): (732_000_000, 1)}
    assert await files_read(stack) == []


@pytest.mark.asyncio
async def test_a_late_price_changes_no_settled_amount(stack, tmp_path, prices):
    """Part priced, priced at zero, and a quarter whose stored usage is not what the file says."""
    lines = [claude_request(f"r{quarter}-{i}", quarter * 15 + 1 + i, out=10, model=NEW)
             for quarter in range(4) for i in range(2)]
    row, transcript = await ended_main(stack, tmp_path, "sess-settled", *lines)
    with sqlite3.connect(stack.database) as conn:
        conn.executemany(
            "UPDATE pricing_usage_buckets SET amount_pico_usd = ?, priced_requests = ? WHERE bucket_epoch = ?",
            [(777, 1, epoch(0)), (0, 2, epoch(15))])
        conn.execute("UPDATE usage_time_buckets SET requests = 3 WHERE bucket_epoch = ?", (epoch(30),))
    usage = bucket_rows(stack.database, row.id)

    prices(NEW)
    assert await files_read(stack) == [str(transcript)]

    assert amounts(stack.database, row.id) == {
        (epoch(0), NEW): (777, 1), (epoch(15), NEW): (0, 2),
        (epoch(30), NEW): (None, 0), (epoch(45), NEW): (1_464_000_000, 2),
    }
    assert bucket_rows(stack.database, row.id) == usage


@pytest.mark.parametrize("state", [{"status": "busy"}, {"status": "waiting"}, {"minutes_ago": 5}],
                         ids=["busy", "waiting", "just-active"])
@pytest.mark.asyncio
async def test_a_late_price_leaves_working_sessions_to_their_own_capture(stack, tmp_path, prices, state):
    for source, transcript in (
        await ended_main(stack, tmp_path, "sess-live", claude_request("a", 1, out=10, model=NEW)),
        await ended_subagent(stack, tmp_path, "cc-live", claude_request("b", 1, out=10, model=NEW)),
    ):
        await ended(stack, source, transcript, minutes_ago=state.get("minutes_ago", 60))
        await stack.repo.update_agent(source.id, status=state.get("status", "offline"))

    prices(NEW)
    assert await files_read(stack) == []


@pytest.mark.asyncio
async def test_a_file_that_grew_after_its_last_capture(stack, tmp_path, prices):
    """A sub-agent is measured whole; a main session's stored usage stands, and what still matches is priced."""
    lines = (claude_request("a", 1, out=10, model=NEW), claude_request("b", 16, out=10, model=NEW))
    more = claude_request("c", 17, out=10, model=NEW)
    main, main_file = await ended_main(stack, tmp_path, "sess-grown", *lines)
    sub, sub_file = await ended_subagent(stack, tmp_path, "cc-grown", *lines)
    for source, transcript in ((main, main_file), (sub, sub_file)):
        append(transcript, more)
        await ended(stack, source, transcript, minutes_ago=31)
        await stack.repo.update_agent(source.id, tokens_measured_at=utc_now() - timedelta(minutes=40))
    usage = (bucket_rows(stack.database, main.id), row_layers(stack.database, main.id))

    prices(NEW)
    assert sorted(await files_read(stack)) == sorted([str(main_file), str(sub_file)])

    assert (bucket_rows(stack.database, main.id), row_layers(stack.database, main.id)) == usage
    assert amounts(stack.database, main.id) == {(epoch(0), NEW): (732_000_000, 1), (epoch(15), NEW): (None, 0)}
    assert amounts(stack.database, sub.id) == {(epoch(0), NEW): (732_000_000, 1), (epoch(15), NEW): (1_464_000_000, 2)}
    assert_adds_up(stack.database, sub.id)


@pytest.mark.asyncio
async def test_a_newer_capture_wins_over_a_late_price(stack, tmp_path, prices):
    row, _ = await ended_main(stack, tmp_path, "sess-raced", claude_request("a", 1, out=10, model=NEW))
    prices(NEW)
    reaper = StateReaper(stack.repo, EventBus(repo=stack.repo))
    try:
        await reaper_cycle(reaper, stack.repo)
        assert reaper._usage_batch is not None
        captured = utc_now()
        await stack.repo.update_agent(row.id, tokens_measured_at=captured)
        await reaper_cycle(reaper, stack.repo)
    finally:
        await reaper.stop()

    assert amounts(stack.database, row.id) == {(epoch(0), NEW): (None, 0)}
    assert (await stack.repo.get_agent(row.id)).tokens_measured_at == captured


@pytest.mark.asyncio
async def test_prices_published_while_a_main_session_is_read_still_reach_it(stack, tmp_path, prices, monkeypatch):
    read = TranscriptUsageCursor.advance

    def read_then_publish(cursor, path):
        usage = read(cursor, path)
        prices(NEW)
        return usage

    with monkeypatch.context() as during:
        during.setattr(TranscriptUsageCursor, "advance", read_then_publish)
        row, transcript = await ended_main(stack, tmp_path, "sess-during", claude_request("a", 1, out=10, model=NEW))
    assert amounts(stack.database, row.id) == {(epoch(0), NEW): (None, 0)}

    assert await files_read(stack) == [str(transcript)]
    assert amounts(stack.database, row.id) == {(epoch(0), NEW): (732_000_000, 1)}
