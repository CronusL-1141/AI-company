"""Backfill of the time-bucketed usage ledger (docs/usage-overview-design.md §7 step 3).

Real transcripts and real Codex logs on a temporary disk, recorded and parsed by the
production code; assertions read the database file. What they pin:

* the preview opens the database read-only and writes nothing, also on a database
  whose ledger table the API has not created yet (and --apply refuses there);
* the report's days are local calendar days, as this machine's time zone rules say;
* applying twice gives the same rows, ``measured_at`` included;
* a source the live capture already wrote is not counted again;
* rows of a transcript deleted since stay as they are;
* charges an earlier version left without their thread, or did not enter, are completed,
  and the sums of the amounts are a function of the charges: made again, the same rows;
* on a node that syncs it runs as that node.
"""

from __future__ import annotations

import asyncio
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
from aiteam.services import usage_backfill
from aiteam.services.token_attribution import parse_transcript_usage
from aiteam.services.usage_backfill import BackfillRefusedError, run_backfill
from aiteam.services.usage_buckets import as_buckets
from aiteam.storage.codex_usage_journal import CodexUsageJournalRepository
from aiteam.storage.engine_pool import engine_pool
from aiteam.storage.repository import StorageRepository
from aiteam.storage.usage_buckets import UsageBucketStore
from aiteam.sync import context as sync_context
from aiteam.sync import node as node_module
from aiteam.types import HarnessId, PricingClaudeBucket, UsageBucket
from aiteam.usage_tally import bucket_epoch
from unit import _codex_plan as plan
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
async def world(tmp_path, monkeypatch, migrated_db):
    projects = tmp_path / "projects"
    projects.mkdir()
    monkeypatch.setattr(agent_context, "_projects_dir", lambda: projects)
    monkeypatch.setattr(session_probe, "_claude_projects_dir", lambda: projects)
    home = tmp_path / "codex"
    home.mkdir()
    built = World(tmp_path / "backfill.sqlite", projects, home)
    migrated_db(built.database)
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


CLAUDE_PRICED_MODEL = "claude-fable-5-1"


def priced_assistant(req: str, at: datetime, out: int, *, model: str = CLAUDE_PRICED_MODEL) -> dict:
    row = assistant(req, at, out)
    row["message"]["model"] = model
    row["message"]["usage"].update(cache_creation_input_tokens=0, speed="standard")
    return row


async def old_claude_bucket(
    world, source: str, *, out: int = 5, requests: int = 1, previous_amount: int | None = None,
) -> None:
    epoch = bucket_epoch(T0.timestamp())
    pricing = None if previous_amount is None else {
        (epoch, CLAUDE_PRICED_MODEL, "standard"): PricingClaudeBucket(
            amount_pico_usd=previous_amount, priced_requests=1,
        ),
    }
    await UsageBucketStore(world.url).write_agent(
        source, harness=HarnessId.CLAUDE_CODE, pricing=pricing,
        buckets=[UsageBucket(
            bucket_epoch=epoch, model=CLAUDE_PRICED_MODEL, service_tier="standard",
            input_tokens=requests, output_tokens=out, cache_creation_tokens=0, cache_read_tokens=100 * requests,
            requests=requests,
        )],
    )


def claude_prices(path: Path) -> dict:
    with closing(sqlite3.connect(path)) as conn:
        return {key: (amount, count) for key, amount, count in conn.execute(
            "SELECT source_id, amount_pico_usd, priced_requests FROM pricing_usage_buckets"
        )}


@pytest.mark.asyncio
@pytest.mark.parametrize("separate", [False, True], ids=["adjacent", "separate-data-and-db"])
async def test_cli_uses_the_target_ledgers_first_price_for_a_new_model(world, tmp_path, monkeypatch, separate):
    from aiteam.services import claude_pricing

    source = await world.agent("new-model", role="leader", session="needs-price")
    transcript(world.projects / "-work" / "needs-price.jsonl",
               priced_assistant("new", T0, 2, model="new-model"))
    other = tmp_path / "different-installation"
    other.mkdir()
    monkeypatch.setenv("AITEAM_DATA_DIR", str(other))
    monkeypatch.delenv("AITEAM_DB_PATH", raising=False)
    await command(world.database, "--apply")
    original_usage = world.rows()
    assert claude_prices(world.database) == {source.id: (None, 0)}

    def publish(folder, price, day):
        monkeypatch.setenv("AITEAM_DATA_DIR", str(folder))
        catalog = claude_pricing.bundled_catalog().model_dump(mode="json")
        rate = next(r for r in catalog["records"] if r["model"] == CLAUDE_PRICED_MODEL and r["speed"] == "standard")
        rate["model"] = "new-model"
        rate["rates"]["input"] = str(price)
        catalog.update(version=f"list-{price}", in_use_from=f"2026-12-{day}T00:00:00Z")
        claude_pricing.save_catalog(claude_pricing.parse_catalog(json.dumps(catalog)),
                                    clock=lambda: datetime.fromisoformat(catalog["in_use_from"]))

    installation = world.database.parent
    if separate:
        installation = tmp_path / "desktop-data"
        installation.mkdir()
    with monkeypatch.context() as active:
        active.setenv("AITEAM_DB_PATH", str(world.database))
        publish(installation, 2, 20)
        publish(installation, 3, 21)
    publish(other, 9, 19)
    assert "将补上金额 1 次" in await command(world.database)
    assert claude_prices(world.database) == {source.id: (None, 0)}
    assert "已补上金额 1 次" in await command(world.database, "--apply")
    # First applicable price at the target: 1 * 2 + 2 * 50 + 100 * 0.25 millionths.
    assert claude_prices(world.database) == {source.id: (127_000_000, 1)}
    assert world.rows() == original_usage
    assert "已补上金额 0 次" in await command(world.database, "--apply")


@pytest.mark.asyncio
async def test_claude_amount_cli_previews_and_applies_without_touching_existing_usage(world):
    # Given old usage, retained prices, and a mix of usable and unusable originals.
    main = await world.agent("matched", role="leader", session="matched")
    transcript(world.projects / "-work" / "matched.jsonl",
               priced_assistant("first", T0, 2), priced_assistant("first", T0, 5),
               priced_assistant("new", T0 + timedelta(minutes=15), 7),
               priced_assistant("unknown", T0, 9, model="claude-unknown-for-test"))
    await old_claude_bucket(world, main.id)
    mismatch = await world.agent("mismatch", role="leader", session="mismatch")
    transcript(world.projects / "-work" / "mismatch.jsonl",
               priced_assistant("first", T0, 5), priced_assistant("second", T0, 10))
    await old_claude_bucket(world, mismatch.id, out=6, requests=2, previous_amount=777)
    gone = await world.agent("gone", role="leader", session="gone", stored=world.projects / "gone.jsonl")
    unregistered = await world.agent("unregistered", role="leader", session="unregistered")
    in_flight = await world.agent("busy", role="leader", session="busy", status="busy")
    transcript(world.projects / "-work" / "busy.jsonl", priced_assistant("live", T0, 5))
    for agent, count in ((gone, 2), (unregistered, 1), (in_flight, 1)):
        await old_claude_bucket(world, agent.id, requests=count)
    with closing(sqlite3.connect(world.database)) as conn, conn:
        # A local ledger row left without a registered agent, and two remote rows.
        for label, origin in (("orphan", ""), ("imported", "import:test"), ("synced", "other-node")):
            conn.execute(
                "INSERT INTO usage_time_buckets "
                "SELECT ?, bucket_epoch, model, service_tier, input_tokens, output_tokens, cache_creation_tokens, "
                "cache_read_tokens, requests, harness, project_id, measured_at, ? FROM usage_time_buckets "
                "WHERE source_id = ?", (label, origin, in_flight.id),
            )
    rows, before = world.rows(), world.digest()

    # When previewing and then applying via the CLI.
    preview = await command(world.database)
    assert "将补上金额 2 次" in preview
    assert world.digest() == before and claude_prices(world.database) == {mismatch.id: (777, 1)}
    applied = await command(world.database, "--apply")
    assert "已补上金额 2 次" in applied
    for output in (preview, applied):
        assert "仍无金额 7 次" in output
        assert "找不到原始记录：2 次" in output
        assert "已不在磁盘" not in output
        assert "与已有用量格不符：1 次" in output
        assert "未登记路径，找不到原始记录：1 次" in output
        assert "未匹配到可回填的来源：1 次" in output
        assert "仍在采集：1 次" in output
        assert "缺少适用价格、请求编号或计价明细，或沿用已有金额：1 次" in output

    # Then only missing facts are written, and the next run sees the persisted result.
    after = world.rows()
    old_keys = {row[:4] for row in rows}
    assert [row for row in after if row[:4] in old_keys] == rows
    assert len(after) == len(rows) + 2
    with closing(sqlite3.connect(world.database)) as conn:
        assert conn.execute(
            "SELECT amount_pico_usd, priced_requests FROM pricing_usage_buckets "
            "WHERE source_id = ? ORDER BY bucket_epoch, model", (main.id,),
        ).fetchall() == [(285_000_000, 1), (None, 0), (385_000_000, 1)]
    assert claude_prices(world.database)[mismatch.id] == (777, 1)
    assert "已补上金额 0 次，仍无金额 7 次" in await command(world.database, "--apply")
    assert world.rows() == after


@pytest.mark.asyncio
async def test_claude_amount_preview_works_before_the_amount_table_exists(world):
    agent = await world.agent("old", role="leader", session="old")
    transcript(world.projects / "-work" / "old.jsonl", priced_assistant("old", T0, 5))
    await old_claude_bucket(world, agent.id)
    with closing(sqlite3.connect(world.database)) as conn, conn:
        conn.execute("DROP TABLE pricing_usage_buckets")
    before = world.digest()

    preview = await command(world.database)

    assert "库里还没有金额汇总的表，预览按尚未入账计算" in preview
    assert "将补上金额 1 次，仍无金额 0 次" in preview
    with pytest.raises(BackfillRefusedError):
        await run_backfill(world.database, apply=True)
    assert world.digest() == before


@pytest.mark.asyncio
async def test_claude_amount_backfill_displaces_a_portable_import(world, tmp_path, monkeypatch):
    remote = World(tmp_path / "remote.sqlite", world.projects, world.home)
    await remote.repo.init_db()
    archive = tmp_path / "remote.jsonl.gz"
    try:
        monkeypatch.setattr(node_module, "hardware_uuid", lambda: "fixture-remote")
        for session, amount in (("overlap", 70), ("remote-only", 80)):
            agent = await remote.agent(session, role="leader", session=session)
            await old_claude_bucket(remote, agent.id, previous_amount=amount)
        assert "已导出 2 次请求" in await command(remote.database, "--output", str(archive), action="export")
    finally:
        await engine_pool.get_engine(remote.url).dispose()

    monkeypatch.setattr(node_module, "hardware_uuid", lambda: "fixture-local")
    assert "新增 2 次请求" in await command(world.database, str(archive), "--name", "测试电脑", action="import")
    assert claude_prices(world.database) == {"claude-code:overlap": (70, 1), "claude-code:remote-only": (80, 1)}

    # The native agent row appears only after importing, so the imported source has the portable ID.
    agent = await world.agent("local", role="leader", session="overlap")
    transcript(world.projects / "-work" / "overlap.jsonl", priced_assistant("local", T0, 5))
    before = world.digest()
    assert "将补上金额 1 次，仍无金额 0 次" in await command(world.database)
    assert world.digest() == before
    assert "已补上金额 1 次，仍无金额 0 次" in await command(world.database, "--apply")
    assert len(world.rows()) == 2
    assert claude_prices(world.database) == {agent.id: (285_000_000, 1), "claude-code:remote-only": (80, 1)}

    assert "新增 0 次请求" in await command(world.database, str(archive), action="import")
    assert "已撤掉「测试电脑」的用量" in await command(world.database, "--remove", "测试电脑", action="imports")
    assert [row[0] for row in world.rows()] == [agent.id]
    assert claude_prices(world.database) == {agent.id: (285_000_000, 1)}


# ---------------------------------------------------------------- Codex labels and amounts


@pytest.mark.asyncio
async def test_the_preview_counts_a_row_to_be_relabelled_once(world, monkeypatch):
    """A session spans several transactions of the backfill; applying relabels all its rows in the first."""
    monkeypatch.setattr(usage_backfill, "CODEX_WINDOWS_PER_TRANSACTION", 1)
    log(world.home, "thread", [meta("thread"), *(modeled_ledger(f"r{n}", 20 * n) for n in range(4))])
    await record_all(CodexUsageJournalRepository(world.url), world.home)
    await run_backfill(world.database, apply=True)
    assert {row[10] for row in world.rows()} == {None} and len(world.rows()) == 4
    team = await world.repo.create_team(name="codex-team", mode="coordinate")
    lead = await world.repo.create_agent(team_id=team.id, name="lead", role="leader", source="hook",
                                         session_id="thread", harness="codex")
    await world.repo.update_agent(lead.id, project_id="proj-late")

    planned = (await run_backfill(world.database, apply=False)).writes["codex"]
    done = (await run_backfill(world.database, apply=True)).writes["codex"]
    assert planned == done and planned.relabelled == 4
    assert {row[10] for row in world.rows()} == {"proj-late"}


def dump(state, table: str) -> list[tuple]:
    with sqlite3.connect(f"file:{state.path}?mode=ro", uri=True) as conn:
        return conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2, 3, 4").fetchall()


async def command(path: Path, *options: str, action: str = "backfill") -> str:
    """Run the usage CLI with the synthetic database and return its output."""
    result = await asyncio.to_thread(
        CliRunner().invoke, usage_cmd.app, [action, "--db", str(path), *options])
    assert result.exit_code == 0, result.output
    return result.output


async def used_for_weeks(state) -> None:
    """Sessions of three weeks, recorded and priced: one through another provider, one a fork's replay."""
    def ago(days: float) -> datetime:
        return state.now - timedelta(days=days)

    for number, days in enumerate((21, 12, 9, 1)):
        thread = f"s{number}"
        plan.write(state.sessions / f"{thread}.jsonl", plan.session(thread, ago(days)), *(
            plan.served(f"{thread}-{n}", ago(days) + timedelta(minutes=10 * n), state.first, thread=thread,
                        tokens=1000 * (n + 1)) for n in range(5)))
    plan.write(state.sessions / "routed.jsonl", plan.session("routed", ago(11), provider="some-gateway"),
               plan.response("routed-1", ago(11), thread="routed"))
    plan.write(state.sessions / "fork.jsonl", plan.session("fork", ago(10), parent_thread_id="elsewhere"),
               plan.response("copied-1", ago(15), thread="elsewhere"))
    recorder = plan.new_recorder(state.url, state.default)
    await recorder.run_once()
    await recorder.stop()


@pytest.mark.asyncio
async def test_the_backfill_completes_what_an_earlier_version_left_out(shared, clock, prices):
    """Charges without their thread, and none at all for usage of more than eight days."""
    prices("only", gpt_6_astra="10")
    await used_for_weeks(shared)
    charges, amounts = dump(shared, "codex_usage_charges"), dump(shared, "pricing_usage_buckets")
    assert len(charges) == 20 and amounts
    with sqlite3.connect(shared.path) as conn:  # the same database as the version before this one would have it
        conn.execute("DELETE FROM codex_usage_charges WHERE response_id NOT LIKE 's3-%'")
        conn.execute("UPDATE codex_usage_charges SET source_id = NULL")
        conn.execute("DELETE FROM pricing_usage_buckets")

    preview = await command(shared.path)
    assert "缺线程的金额行：将补上 5 次" in preview
    assert "没有入账的请求：将补成待计价 15 次" in preview
    assert "经其他服务商，没有价格 1" in preview and "分叉会话重放的副本 1" in preview
    assert dump(shared, "pricing_usage_buckets") == [] and len(dump(shared, "codex_usage_charges")) == 5

    applied = await command(shared.path, "--apply")
    assert "已补上 5 次" in applied and "已补成待计价 15 次" in applied
    assert dump(shared, "pricing_usage_buckets") == [row for row in amounts if row[0] == "s3"]
    again = await command(shared.path)  # also while what was entered still waits for its price
    assert "将补上 0 次" in again and "将补成待计价 0 次" in again and "与金额行不一致的格：0" in again
    assert "有金额、对不上用量的格：0\n" in again

    recorder = plan.new_recorder(shared.url, shared.default)
    await recorder.run_once()  # the running service prices them
    await recorder.stop()
    assert dump(shared, "pricing_usage_buckets") == amounts
    with sqlite3.connect(shared.path) as conn:
        found = conn.execute("SELECT response_id, source_id, occurred_at, status, catalog_from, amount_pico_usd "
                             "FROM codex_usage_charges ORDER BY 1").fetchall()
    assert len(found) == 20 and all(row[1] and row[3] == "priced" for row in found)
    await command(shared.path, "--apply")
    assert dump(shared, "pricing_usage_buckets") == amounts


@pytest.mark.asyncio
async def test_the_sums_can_be_made_again_from_the_charges_alone(shared, clock, prices):
    prices("only", gpt_6_astra="10")
    await used_for_weeks(shared)
    charges, amounts = dump(shared, "codex_usage_charges"), dump(shared, "pricing_usage_buckets")
    with sqlite3.connect(shared.path) as conn:
        conn.execute("DELETE FROM pricing_usage_buckets WHERE source_id != 's1'")
        conn.execute("UPDATE pricing_usage_buckets SET amount_pico_usd = 1")
    prices("another", gpt_6_astra="99")  # adding up again is not pricing again
    assert f"与金额行不一致的格：{len(amounts)}" in await command(shared.path)
    await command(shared.path, "--apply")
    assert dump(shared, "pricing_usage_buckets") == amounts
    assert dump(shared, "codex_usage_charges") == charges


@pytest.mark.asyncio
async def test_the_backfill_of_a_center_leaves_its_edges_usage_alone(shared, clock, prices, monkeypatch):
    """A center holds its edges' journals too: their usage and amounts come from the edges, already added up."""
    prices("only", gpt_6_astra="10")
    try:
        for node, origins in (("edge-1", ("", "edge-1")), ("center-1", ("center-1",))):
            sync_context.set_process_node(node, node.partition("-")[0], own_origins=origins)
            plan.write(shared.sessions / f"{node}.jsonl", plan.session(node, shared.now - timedelta(days=12)),
                       plan.served(f"r-{node}", shared.now - timedelta(days=12), shared.first, thread=node))
            await record_all(CodexUsageJournalRepository(shared.url), shared.default)
    finally:
        sync_context.set_process_node("", "standalone")
    with sqlite3.connect(shared.path) as conn:
        conn.execute("DELETE FROM codex_usage_charges")  # only its own ever had one on the center
        conn.execute("INSERT OR REPLACE INTO sync_state (id, node_id, capture, registered_node, registered_role, "
                     "hardware_uuid) VALUES (1, 'center-1', 0, 'center-1', 'center', 'THIS-MACHINE')")
    monkeypatch.setattr(node_module, "hardware_uuid", lambda: "THIS-MACHINE")
    try:
        assert "已补成待计价 1 次" in await command(shared.path, "--apply")
        recorder = plan.new_recorder(shared.url, shared.default)
        await recorder._price({})
    finally:
        sync_context.set_process_node("", "standalone")
    for table in ("usage_time_buckets", "pricing_usage_buckets"):
        with sqlite3.connect(shared.path) as conn:
            assert conn.execute(f"SELECT source_id, origin_node FROM {table}").fetchall() == [("center-1", "center-1")]


@pytest.mark.parametrize("has_file", [True, False], ids=["readable", "missing"])
async def test_previous_price_with_a_different_local_origin_is_not_reported_as_missing(world, has_file):
    agent = await world.agent("priced-before-sync", role="leader", session="previous")
    if has_file:
        transcript(world.projects / "-work" / "previous.jsonl", priced_assistant("request", T0, 5))
    await old_claude_bucket(world, agent.id, previous_amount=777)
    with closing(sqlite3.connect(world.database)) as conn, conn:
        conn.execute("UPDATE pricing_usage_buckets SET origin_node = 'desk'")
    sync_context.set_process_node("desk", "edge", own_origins=("", "desk"))
    try:
        for apply in (False, True):
            report = await run_backfill(world.database, apply=apply)
            assert report.claude_amounts.remaining_requests == 0
            assert report.claude_amounts.newly_priced == 0
            assert claude_prices(world.database) == {agent.id: (777, 1)}
    finally:
        sync_context.set_process_node("", "standalone")


def installed_profiles(tmp_path: Path, monkeypatch, *profiles: Path) -> None:
    from aiteam.paths import INSTALLS_FILE

    data = tmp_path / "backfill-data"
    data.mkdir()
    monkeypatch.setenv("AITEAM_DATA_DIR", str(data))
    records = [{"host": "cc", "config_dir": str(root)} for root in profiles]
    (data / INSTALLS_FILE).write_text(json.dumps(records), encoding="utf-8")


@pytest.mark.asyncio
async def test_cli_recovers_a_moved_transcript_only_for_identical_existing_usage(world, tmp_path, monkeypatch):
    # Given the former config no longer exists and the current profile has never run this session.
    original = tmp_path / "previous" / "projects" / "-work" / "renamed.jsonl"
    agent = await world.agent("renamed", role="leader", session="renamed", stored=original)
    await old_claude_bucket(world, agent.id)
    other = tmp_path / "profile B"
    installed_profiles(tmp_path, monkeypatch, other)
    transcript(other / "projects" / "-moved" / original.name,
               priced_assistant("one", T0, 5),
               priced_assistant("unrelated", T0 + timedelta(minutes=15), 8))

    # When a user previews, applies and repeats the same backfill.
    before, facts = world.digest(), world.rows()
    assert "将补上金额 1 次，仍无金额 0 次" in await command(world.database)
    assert before == world.digest() and claude_prices(world.database) == {}
    assert "已补上金额 1 次，仍无金额 0 次" in await command(world.database, "--apply")
    assert "已补上金额 0 次，仍无金额 0 次" in await command(world.database, "--apply")

    # Then a filename alone can neither create usage nor redirect a registered path.
    assert world.rows() == facts
    assert claude_prices(world.database) == {agent.id: (285_000_000, 1)}
    assert (await world.repo.get_agent(agent.id)).transcript_path == str(original)
    assert not original.parent.exists()


@pytest.mark.asyncio
async def test_duplicate_member_names_select_by_ledger_facts_instead_of_first_file(world, tmp_path, monkeypatch):
    # Given a matching copy in a later profile and a wrong one in the current profile.
    old = tmp_path / "old" / "projects" / "-p" / "main" / "subagents" / "agent-worker.jsonl"
    member = await world.agent("worker", session="main", cc_id="worker", stored=old)
    await old_claude_bucket(world, member.id)
    other = tmp_path / "another"
    installed_profiles(tmp_path, monkeypatch, other)
    transcript(world.projects / "-p" / "main" / "subagents" / old.name, priced_assistant("wrong", T0, 9))
    transcript(other / "projects" / "-p" / "main" / "subagents" / "workflows" / "nested" / old.name,
               priced_assistant("right", T0, 5))
    facts = world.rows()

    # When the first file has the right name but different counters.
    result = await run_backfill(world.database, apply=True)

    # Then a later exact match supplies the price only once.
    assert result.claude_amounts.newly_priced == 1 and result.claude_amounts.remaining_requests == 0
    assert claude_prices(world.database) == {member.id: (285_000_000, 1)}
    assert world.rows() == facts


@pytest.mark.asyncio
async def test_moved_transcript_must_match_existing_usage_and_cannot_invent_a_new_quarter(world, tmp_path, monkeypatch):
    original = tmp_path / "retired" / "projects" / "-a" / "moved.jsonl"
    agent = await world.agent("moved", role="leader", session="moved", stored=original)
    await old_claude_bucket(world, agent.id)
    other = tmp_path / "different"
    installed_profiles(tmp_path, monkeypatch, other)
    transcript(other / "projects" / "-b" / original.name,
               priced_assistant("different", T0, 10), priced_assistant("extra", T0 + timedelta(minutes=30), 8))
    facts = world.rows()

    for apply in (False, True):
        report = await run_backfill(world.database, apply=apply)
        assert report.claude_amounts.newly_priced == 0
        assert report.claude_amounts.remaining_requests == report.claude_amounts.unpriced["mismatched_usage"] == 1
        assert world.rows() == facts
        assert claude_prices(world.database) == {}
        assert (await world.repo.get_agent(agent.id)).transcript_path == str(original)


@pytest.mark.asyncio
async def test_a_corrupt_copy_does_not_mask_the_matching_registered_profile(world, tmp_path, monkeypatch):
    from aiteam.storage.cc_session_config_dirs import CcSessionConfigDirStore

    old = tmp_path / "gone" / "projects" / "-work" / "job.jsonl"
    row = await world.agent("history", role="leader", session="job", stored=old)
    await old_claude_bucket(world, row.id)
    broken = priced_assistant("r", T0, 5)
    broken["message"]["usage"]["input_tokens"] = "corrupt"
    transcript(world.projects / "-work" / old.name, broken)
    root = tmp_path / "only-reported"
    transcript(root / "projects" / "-work" / old.name, priced_assistant("r", T0, 5))
    await CcSessionConfigDirStore(world.url).save(
        "different-session", str(root), seen_at=T0, forget_before=T0 - timedelta(days=1),
    )

    report = await run_backfill(world.database, apply=True)

    assert report.claude_amounts.newly_priced == 1
    assert claude_prices(world.database) == {row.id: (285_000_000, 1)}


@pytest.mark.asyncio
async def test_moved_copies_are_checked_independently_per_quarter(world, tmp_path, monkeypatch):
    first, second = tmp_path / "one", tmp_path / "two"
    installed_profiles(tmp_path, monkeypatch, first, second, first)
    row = await world.agent("main", role="leader", session="main", stored=tmp_path / "lost" / "main.jsonl")
    original = [priced_assistant("a", T0, 5), priced_assistant("b", T0 + timedelta(minutes=15), 6)]
    prior = transcript(tmp_path / "old.jsonl", *original)
    await UsageBucketStore(world.url).write_agent(
        row.id, harness=HarnessId.CLAUDE_CODE, buckets=as_buckets(parse_transcript_usage(prior)["buckets"]),
    )
    initial = world.rows()
    transcript(first / "projects" / "-work" / "main.jsonl",
               original[0], priced_assistant("wrong-b", T0 + timedelta(minutes=15), 7))
    transcript(second / "projects" / "-work" / "main.jsonl", priced_assistant("wrong-a", T0, 9), original[1])

    report = await run_backfill(world.database, apply=True)

    assert report.claude_amounts.newly_priced == 2 and report.claude_amounts.remaining_requests == 0
    assert world.rows() == initial
    with closing(sqlite3.connect(world.database)) as conn:
        assert conn.execute(
            "SELECT amount_pico_usd FROM pricing_usage_buckets ORDER BY bucket_epoch"
        ).fetchall() == [(285_000_000,), (335_000_000,)]


@pytest.mark.asyncio
async def test_scans_each_tree_once_and_prefers_existing_paths(world, tmp_path, monkeypatch):
    from collections import Counter

    profile = tmp_path / "additional"
    elsewhere = profile / "projects"
    installed_profiles(tmp_path, monkeypatch, profile, profile)
    existing = transcript(world.projects / "-work" / "active.jsonl", priced_assistant("live", T0, 9))
    direct = await world.agent("registered", role="leader", session="active", stored=existing)
    await old_claude_bucket(world, direct.id)
    transcript(elsewhere / "-work" / existing.name, priced_assistant("other", T0, 5))
    moved = []
    for i in range(12):
        stem = f"lost-{i}"
        old = tmp_path / "absent" / "projects" / "-work" / f"{stem}.jsonl"
        agent = await world.agent(stem, role="leader", session=stem, stored=old)
        await old_claude_bucket(world, agent.id)
        transcript(elsewhere / "-work" / old.name, priced_assistant("exact", T0, 5))
        moved.append(agent.id)
    calls = Counter()
    scan = Path.rglob

    def count_scans(path, *args, **kwargs):
        if path in (elsewhere, world.projects):
            calls[path] += 1
        return scan(path, *args, **kwargs)

    monkeypatch.setattr(Path, "rglob", count_scans)
    report = await run_backfill(world.database, apply=True)

    assert calls == {world.projects: 1, elsewhere: 1}
    assert report.claude_amounts.newly_priced == len(moved)
    assert report.claude_amounts.unpriced["mismatched_usage"] == 1
    assert claude_prices(world.database) == dict.fromkeys(moved, (285_000_000, 1))


@pytest.mark.asyncio
@pytest.mark.parametrize("difference", [
    "input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "requests",
])
async def test_filename_recovery_requires_every_counter(world, tmp_path, monkeypatch, difference):
    old = tmp_path / "retired" / "projects" / "-work" / "counter.jsonl"
    agent = await world.agent("counter", role="leader", session="counter", stored=old)
    await old_claude_bucket(world, agent.id, requests=2 if difference == "requests" else 1)
    other = tmp_path / "other"
    installed_profiles(tmp_path, monkeypatch, other)
    candidate = priced_assistant("found", T0, 5)
    observed = candidate["message"]["usage"]
    if difference == "requests":
        observed.update(input_tokens=2, cache_read_input_tokens=200)
    else:
        observed[difference] += 1
    transcript(other / "projects" / "-p" / old.name, candidate)
    before = world.rows()

    report = await run_backfill(world.database, apply=True)

    assert report.claude_amounts.unpriced["mismatched_usage"] == (2 if difference == "requests" else 1)
    assert world.rows() == before
    assert claude_prices(world.database) == {}
