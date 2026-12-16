"""What a database of the last release comes to once this version has filled in its history (task 5d463ec0).

The tagged release itself records the logs, as its users' databases have them. This version
then takes the database over: its recorder reads the logs again, where they are still there,
and ``aiteam usage backfill --apply`` completes the rest. What the overview page receives has
to be what a new installation shows for the same logs, and every amount has to be the amount
of usage that is shown.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from aiteam.api.deps import get_repository
from aiteam.api.routes import pricing_usage, usage
from aiteam.services.usage_backfill import run_backfill
from aiteam.storage.partition import import_origin
from aiteam.storage.repository import StorageRepository
from tests.integration.service_machine import legacy_install
from tests.unit._codex_plan import (
    new_database,
    new_recorder,
    response,
    served,
    session,
    two_accounts_in_one_log_directory,
    write,
)

from .usage_transfer_helpers import Machine

# A day three weeks ago, at noon: no open window, and no midnight near.
AT = (datetime.now(UTC) - timedelta(days=20)).replace(hour=12, minute=0, second=0, microsecond=0)
RESET = AT + timedelta(days=3)

RECORD = """
import asyncio, sys
from pathlib import Path
from aiteam.services.codex_usage_recorder import CodexUsageRecorder
from aiteam.storage.codex_usage_journal import CodexUsageJournalRepository
from aiteam.storage.repository import StorageRepository
from aiteam.storage.usage_buckets import UsageBucketStore

async def main(url, home):
    await StorageRepository(db_url=url).init_db()
    recorder = CodexUsageRecorder(CodexUsageJournalRepository(url), codex_home=Path(home), max_scan_seconds=30,
                                  buckets=UsageBucketStore(url))
    print((await recorder.run_once())["observations_seen"])
    await recorder.stop()

asyncio.run(main(*sys.argv[1:]))
"""


@pytest_asyncio.fixture
async def shared(tmp_path):
    async with two_accounts_in_one_log_directory(tmp_path) as state:
        yield state


def minutes(count: float) -> datetime:
    return AT + timedelta(minutes=count)


def recorded_by_the_release(state, tmp_path: Path, *, database: Path | None = None) -> Path:
    """A database as v1.18.2 leaves it after reading the logs."""
    database = database if database is not None else tmp_path / "upgraded.db"
    source = legacy_install(tmp_path / "v1.18.2")
    done = subprocess.run([sys.executable, "-c", RECORD, f"sqlite+aiosqlite:///{database}", str(state.default)],
                          env={**os.environ, "PYTHONPATH": str(source)}, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    assert int(done.stdout) > 0
    return database


async def brought_up_to_date(state, database: Path) -> dict:
    """This version on ``database``: started, the history filled in, and what waited for a price priced."""
    url = f"sqlite+aiosqlite:///{database}"
    await new_database(url)
    for _ in range(2):
        recorder = new_recorder(url, state.default)
        await recorder.run_once()
        await recorder.stop()
        report = await run_backfill(database, apply=True)
    again = await run_backfill(database, apply=True)
    assert again.writes["codex"].inserted == again.writes["codex"].updated == 0
    assert report.amounts == again.amounts
    assert again.amounts.without_usage == 0
    return {"cells": cells(database), **{split: await overview(url, split) for split in ("model", "project", "none")}}


def cells(database: Path) -> list[list[tuple]]:
    """Every quarter hour of every session in the database: the usage, and the amounts under the same keys."""
    key = "source_id, bucket_epoch, model, service_tier"
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as db:
        return [db.execute(f"SELECT {key}, {numbers} FROM {table} ORDER BY {key}").fetchall() for table, numbers in (
            ("usage_time_buckets", "input_tokens, output_tokens, requests, project_id"),
            ("pricing_usage_buckets", "amount_pico_usd, priced_requests, assumed_tier_requests"))]


async def overview(url: str, split: str) -> list[dict]:
    """What both answers of the overview page say of each of the last thirty days, usage beside amount."""
    app = FastAPI()
    app.include_router(usage.router)
    app.include_router(pricing_usage.router)
    app.dependency_overrides[get_repository] = lambda: StorageRepository(db_url=url)
    asked = {"grain": "day", "span": 30, "group_by": split}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        answers = [await client.get(path, params=asked) for path in ("/api/usage/series", "/api/pricing/usage-series")]
    assert [answer.status_code for answer in answers] == [200, 200], [answer.text[:300] for answer in answers]
    used, cost = (answer.json()["data"]["buckets"] for answer in answers)
    return [{"day": one["start"], "used": one["values"], "cost": other["values"], "unpriced": other["unpriced"]}
            for one, other in zip(used, cost, strict=True) if one["values"] or other["values"]]


def came_to(answer: dict) -> tuple[int, Decimal, int]:
    """Messages, dollars and messages without an amount of everything shown."""
    (day,) = answer["none"]
    (used,), (cost,) = day["used"].values(), day["cost"].values()
    return used["requests"], Decimal(cost["amount_usd"]), cost["unpriced_requests"]


def write_fork_logs(directory: Path) -> tuple[Path, Path]:
    """The release read a fork's log as its parent's from the repeated session line on."""
    inherited = served("inherited", minutes(0), RESET, thread="root", tokens=50_000)
    write(directory / "root.jsonl", session("root", minutes(-5)), inherited,
          served("root-later", minutes(70), RESET, thread="root", tokens=10_000))
    fork = write(directory / "fork.jsonl", session("fork", minutes(50), forked_from_id="root"),
                 session("root", minutes(-5)), inherited,
                 served("fork-1", minutes(60), RESET, thread="fork", tokens=2_000),
                 served("fork-2", minutes(62), RESET, thread="fork", tokens=3_000, tier="fast"),
                 served("fork-3", minutes(80), RESET, thread="fork", tokens=4_000))
    # Forked from a sub-agent: the session line repeated last is a child's too.
    nested = write(directory / "nested.jsonl", session("nested", minutes(90), parent_thread_id="helper"),
                   session("helper", minutes(85), parent_thread_id="root"),
                   served("nested-1", minutes(100), RESET, thread="nested", tokens=7_000))
    return fork, nested


@pytest.mark.parametrize("logs", ["still there", "deleted since"])
async def test_a_forks_usage_and_its_amount_are_the_forks_after_an_upgrade(shared, tmp_path, logs):
    write_fork_logs(shared.sessions)
    fresh = await brought_up_to_date(shared, shared.path)
    assert came_to(fresh) == (6, Decimal("0.79"), 0)  # 76,000 tokens at $10 per million, 3,000 of them twice that

    old = recorded_by_the_release(shared, tmp_path)
    if logs == "deleted since":
        for path in shared.sessions.glob("*.jsonl"):
            path.unlink()
    assert await brought_up_to_date(shared, old) == fresh


async def test_transferring_upgraded_codex_forks_after_their_logs_were_deleted(shared, tmp_path):
    fork_logs = write_fork_logs(shared.sessions)
    source = Machine(tmp_path / "source")
    (source.home / ".aiteam").mkdir(parents=True)
    recorded_by_the_release(shared, tmp_path, database=source.db)
    for path in fork_logs:
        path.unlink()

    destination = await Machine.create(tmp_path / "destination")
    try:
        await brought_up_to_date(shared, source.db)
        assert source.sql("""
            SELECT source_id, sum(requests), sum(input_tokens)
            FROM usage_time_buckets GROUP BY source_id ORDER BY source_id
        """) == [("fork", 3, 9_000), ("nested", 1, 7_000), ("root", 2, 60_000)]
        assert source.sql("""
            SELECT source_id, sum(priced_requests), sum(amount_pico_usd)
            FROM pricing_usage_buckets GROUP BY source_id ORDER BY source_id
        """) == [("fork", 3, 120_000_000_000), ("nested", 1, 70_000_000_000), ("root", 2, 600_000_000_000)]

        assert destination.snapshot() == ([], [])
        archive = source.export(tmp_path / "forks.jsonl.gz", hardware="55555555-5555-5555-5555-555555555555")
        destination.import_file(archive, "Upgraded computer", hardware="66666666-6666-6666-6666-666666666666")
        [registration] = destination.sql("SELECT computer_id, requests, complete FROM usage_imports")
        computer, requests, complete = registration
        assert (requests, complete) == (6, 1)
        origin = import_origin(computer).encode()
        for source_rows, imported_rows in zip(source.snapshot(), destination.snapshot(), strict=True):
            # Both tables end in origin_node. The remaining columns must survive byte for byte.
            assert {row[-1] for row in source_rows} == {b""}
            assert imported_rows == [(*row[:-1], origin) for row in source_rows]
    finally:
        await source.engine.dispose()
        await destination.engine.dispose()


async def test_the_preview_says_how_many_amounts_have_no_usage_to_be_shown_with(shared, tmp_path):
    """Reading the logs again prices the fork; its usage is history, which the command fills in."""
    write(shared.sessions / "fork.jsonl", session("fork", minutes(50), forked_from_id="root"),
          session("root", minutes(-5)), served("own", minutes(60), RESET, thread="fork"))
    old = recorded_by_the_release(shared, tmp_path)
    await new_database(url := f"sqlite+aiosqlite:///{old}")
    recorder = new_recorder(url, shared.default)
    await recorder.run_once()
    await recorder.stop()
    preview, applied, again = [(await run_backfill(old, apply=apply)).amounts for apply in (False, True, True)]
    assert (preview.without_usage, applied.without_usage, again.without_usage) == (1, 0, 0)
    assert preview.wrong_sums == applied.wrong_sums == 0


@pytest.mark.parametrize("logs", ["still there", "deleted since"])
async def test_what_has_an_amount_does_not_depend_on_the_logs_being_there(shared, tmp_path, logs):
    """Only usage through OpenAI has one, also where a reply of another provider states a plan's window."""
    for number, stated in enumerate(({"provider": "openai"}, {"provider": "some-gateway"}, {"provider": None})):
        write(shared.sessions / f"s{number}.jsonl", session(f"s{number}", minutes(0), **stated),
              served(f"r{number}", minutes(1), RESET, thread=f"s{number}"),
              response(f"no-window-{number}", minutes(2), thread=f"s{number}"))
    fresh = await brought_up_to_date(shared, shared.path)
    assert came_to(fresh) == (6, Decimal("0.02"), 4)
    old = recorded_by_the_release(shared, tmp_path)
    if logs == "deleted since":
        for path in shared.sessions.glob("*.jsonl"):
            path.unlink()
    assert await brought_up_to_date(shared, old) == fresh
