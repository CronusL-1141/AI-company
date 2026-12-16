"""Backfill of the time-bucketed usage ledger (docs/usage-overview-design.md §7 step 3).

Real transcripts and real Codex logs on a temporary disk, recorded and parsed by the
production code; assertions read the database file. What they pin:

* the preview opens the database read-only and writes nothing, also on a database
  whose ledger table the API has not created yet (and --apply refuses there);
* the report's days are local calendar days, as this machine's time zone rules say;
* applying twice gives the same rows, ``measured_at`` included;
* a source the live capture already wrote is not counted again;
* rows of a transcript deleted since stay as they are.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from typer.testing import CliRunner

from aiteam.api import agent_context, session_probe
from aiteam.cli.commands import usage_cmd
from aiteam.clock import utc_now
from aiteam.services.token_attribution import parse_transcript_usage
from aiteam.services.usage_backfill import BackfillRefusedError, run_backfill
from aiteam.services.usage_buckets import as_buckets
from aiteam.storage.codex_usage_journal import CodexUsageJournalRepository
from aiteam.storage.engine_pool import engine_pool
from aiteam.storage.repository import StorageRepository
from aiteam.storage.usage_buckets import UsageBucketStore
from aiteam.types import HarnessId
from aiteam.usage_tally import bucket_epoch
from unit._codex_journal import START, log, meta, modeled_ledger, record_all

# Twelve hours apart: two different local days in every time zone.
T0 = datetime(2026, 11, 21, 6, 0, tzinfo=UTC)
COLUMNS = ("source_id", "bucket_epoch", "model", "service_tier", "input_tokens", "output_tokens",
           "cache_creation_tokens", "cache_read_tokens", "requests", "harness", "project_id", "measured_at")


def assistant(req: str, at: datetime, out: int) -> dict:
    return {"type": "assistant", "requestId": req, "timestamp": at.isoformat().replace("+00:00", "Z"),
            "message": {"role": "assistant", "model": "claude-test-1", "usage": {
                "input_tokens": 1, "output_tokens": out, "cache_creation_input_tokens": 10,
                "cache_read_input_tokens": 100, "service_tier": "standard"}}}


def transcript(path: Path, *rows: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def local_date(at: datetime) -> date:
    """The local calendar day of a bucket's start, from the C library's view of local time."""
    moment = time.localtime(bucket_epoch(at.timestamp()))
    return date(moment.tm_year, moment.tm_mon, moment.tm_mday)


class World:
    def __init__(self, database: Path, projects: Path, home: Path) -> None:
        self.database, self.projects, self.home = database, projects, home
        self.url = f"sqlite+aiosqlite:///{database}"
        self.repo = StorageRepository(db_url=self.url)

    def rows(self) -> list[tuple]:
        with sqlite3.connect(self.database) as conn:
            return conn.execute(f"SELECT {', '.join(COLUMNS)} FROM usage_time_buckets "
                                "ORDER BY source_id, bucket_epoch, model").fetchall()

    def digest(self) -> str:
        """The database file and its write-ahead log: a write lands in one or the other."""
        wal = self.database.with_name(self.database.name + "-wal")
        return hashlib.sha256(self.database.read_bytes() + (wal.read_bytes() if wal.exists() else b"")).hexdigest()

    async def agent(self, name: str, *, role: str = "worker", session: str, cc_id: str | None = None,
                    stored: Path | None = None, status: str = "offline", active_minutes_ago: float = 120):
        team = await self.repo.get_team_by_name("team-backfill") or await self.repo.create_team(
            name="team-backfill", mode="coordinate")
        agent = await self.repo.create_agent(team_id=team.id, name=name, role=role, source="hook",
                                             session_id=session, cc_tool_use_id=cc_id,
                                             transcript_path=str(stored) if stored else None)
        await self.repo.update_agent(agent.id, status=status, project_id="proj-a",
                                     last_active_at=utc_now() - timedelta(minutes=active_minutes_ago))
        return agent


@pytest_asyncio.fixture
async def world(tmp_path, monkeypatch):
    projects = tmp_path / "projects"
    projects.mkdir()
    monkeypatch.setattr(agent_context, "_projects_dir", lambda: projects)
    monkeypatch.setattr(session_probe, "_claude_projects_dir", lambda: projects)
    home = tmp_path / "codex"
    home.mkdir()
    built = World(tmp_path / "backfill.sqlite", projects, home)
    await built.repo.init_db()
    yield built
    await engine_pool.get_engine(built.url).dispose()


async def populate(world: World) -> dict[str, object]:
    """A main session found by its id, a sub-agent by its stored path, one gone, one running, Codex."""
    main = transcript(world.projects / "-work" / "sess-main.jsonl",
                      assistant("m1", T0, 5), assistant("m1", T0 + timedelta(seconds=3), 50),
                      assistant("m2", T0 + timedelta(hours=12), 60))
    lead = await world.agent("lead", role="leader", session="sess-main")
    sub_path = transcript(world.projects / "-work" / "sess-main" / "subagents" / "agent-cc1.jsonl",
                          assistant("s1", T0 + timedelta(minutes=20), 9))
    sub = await world.agent("sub", session="sess-main", cc_id="cc1", stored=sub_path)
    await world.agent("gone", session="sess-main", cc_id="cc2", stored=world.projects / "nowhere.jsonl")
    running = transcript(world.projects / "-work" / "sess-main" / "subagents" / "agent-cc3.jsonl",
                         assistant("r1", T0, 1))
    await world.agent("running", session="sess-main", cc_id="cc3", stored=running, status="busy",
                      active_minutes_ago=1)
    log(world.home, "codex-thread", [meta("codex-thread"), modeled_ledger("x1", 1), modeled_ledger("x2", 2)])
    await record_all(CodexUsageJournalRepository(world.url), world.home)
    return {"main": main, "lead": lead, "sub": sub, "sub_path": sub_path}


@pytest.mark.asyncio
async def test_preview_writes_nothing_and_counts_local_days(world):
    await populate(world)
    before = world.digest()

    report = await run_backfill(world.database, apply=False)

    assert world.digest() == before and world.rows() == []
    claude = report.sources["claude-code"]
    assert (claude["found"], claude["transcript_gone"], claude["in_flight"]) == (2, 1, 1)
    days = {day: (stat.buckets, len(stat.sources), stat.requests)
            for (harness, day), stat in report.days.items() if harness == "claude-code"}
    # Three buckets with one request each; which local days they land on depends on this machine's zone.
    per_day: dict[date, list[str]] = {}
    for at, source in ((T0, "main"), (T0 + timedelta(minutes=20), "sub"), (T0 + timedelta(hours=12), "main")):
        per_day.setdefault(local_date(at), []).append(source)
    expected = {day: (len(sources), len(set(sources)), len(sources)) for day, sources in per_day.items()}
    assert days == expected
    assert report.earliest_day("claude-code") == min(expected)
    assert report.writes["claude-code"].inserted == 3
    assert report.rows_behind_file == 2  # both rows were never measured: their file is ahead of them
    codex_day = local_date(START)
    assert {day: stat.requests for (harness, day), stat in report.days.items() if harness == "codex"} == {
        codex_day: 2,
    }


@pytest.mark.asyncio
async def test_preview_works_before_the_api_built_the_table_and_apply_refuses(world):
    await populate(world)
    with sqlite3.connect(world.database) as conn:  # the shape of a database from before this version
        conn.execute("DROP TABLE usage_time_buckets")
    before = world.digest()

    report = await run_backfill(world.database, apply=False)
    assert not report.ledger_present and report.writes["claude-code"].inserted == 3
    assert report.writes["codex"].inserted == 1
    assert world.digest() == before
    with pytest.raises(BackfillRefusedError):
        await run_backfill(world.database, apply=True)
    assert world.digest() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("apply", [False, True], ids=["preview", "apply"])
async def test_backfill_targets_the_literal_percent_filename(world, tmp_path, apply):
    # Both names are valid databases. Decoding the literal %20 again selects the other one.
    await populate(world)
    selected = tmp_path / "usage backup%20literal.sqlite"
    other = tmp_path / "usage backup literal.sqlite"
    with closing(sqlite3.connect(world.database)) as source:
        for path in (selected, other):
            with closing(sqlite3.connect(path)) as copy:
                source.backup(copy)
    with closing(sqlite3.connect(other)) as copy, copy:
        copy.execute("DELETE FROM agents")
    before = other.read_bytes()

    report = await run_backfill(selected, apply=apply)

    assert other.read_bytes() == before
    assert report.writes["claude-code"].inserted == 3
    with closing(sqlite3.connect(selected)) as target:
        count = target.execute("SELECT count(*) FROM usage_time_buckets").fetchone()[0]
    assert count == (4 if apply else 0)


@pytest.mark.asyncio
async def test_apply_twice_gives_the_same_rows(world):
    await populate(world)
    first = await run_backfill(world.database, apply=True)
    rows = world.rows()
    assert first.writes["claude-code"].inserted == 3 and first.writes["codex"].inserted == 1
    assert {row[9] for row in rows} == {"claude-code", "codex"}

    second = await run_backfill(world.database, apply=True)
    assert world.rows() == rows  # measured_at included
    assert second.writes["claude-code"].unchanged == 3 and second.writes["claude-code"].inserted == 0
    assert second.writes["codex"].unchanged == 1 and second.writes["codex"].updated == 0


@pytest.mark.asyncio
async def test_a_source_the_live_capture_wrote_is_not_counted_again(world):
    made = await populate(world)
    usage = parse_transcript_usage(made["main"])
    store = UsageBucketStore(world.url)
    await store.write_agent(made["lead"].id, harness=HarnessId.CLAUDE_CODE,  # what the live capture calls
                            buckets=as_buckets(usage["buckets"]))
    live = world.rows()

    report = await run_backfill(world.database, apply=True)

    assert [row for row in world.rows() if row[0] == made["lead"].id] == live
    assert report.writes["claude-code"].unchanged == 2 and report.writes["claude-code"].inserted == 1
    requests = sum(row[8] for row in world.rows() if row[9] == "claude-code")
    assert requests == 3  # m1, m2, s1: each once


@pytest.mark.asyncio
async def test_rows_of_a_deleted_transcript_stay(world):
    made = await populate(world)
    await run_backfill(world.database, apply=True)
    rows = world.rows()

    made["sub_path"].unlink()
    report = await run_backfill(world.database, apply=True)

    assert world.rows() == rows
    assert report.sources["claude-code"]["transcript_gone"] == 2


def test_the_command_previews_by_default(world):
    result = CliRunner().invoke(usage_cmd.app, ["backfill", "--db", str(world.database)])
    assert result.exit_code == 0, result.output
    assert "只读打开" in result.output and "预览：没有写入任何数据" in result.output
    assert world.rows() == []
