"""The recorder looks where a session may be writing, and still records all it ever did.

Logs are written the way Codex does (``_codex_plan``) and read by the production
recorder; every assertion about what is recorded reads the database. "Looking at every
log" is a recorder whose every tick is a whole sweep: how all of them worked before.
"""

from __future__ import annotations

import asyncio
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from aiteam.api.deps import get_hook_translator
from aiteam.api.event_bus import EventBus
from aiteam.api.hook_translator import HookTranslator
from aiteam.api.routes import hooks
from aiteam.clock import utc_now
from aiteam.services import codex_usage_pricer, codex_usage_recorder, codex_usage_schedule
from aiteam.services.codex_usage_recorder import CodexUsageRecorder
from aiteam.services.codex_usage_schedule import FOLLOWED_FOR, WHOLE_SWEEP_EVERY
from aiteam.services.pricing import bundled_catalog, catalog_text
from aiteam.storage.connection import get_session
from aiteam.storage.engine_pool import engine_pool
from aiteam.storage.models import (
    CodexUsageChargeModel,
    CodexUsageObservationModel,
    CodexUsageSourceCursorModel,
    PricingCatalogPeriodModel,
    PricingUsageBucketModel,
    UsageTimeBucketModel,
)
from aiteam.storage.repository import StorageRepository
from aiteam.storage.usage_buckets import UsageBucketStore
from plugin.harness.codex.hooks.codex_observation import enrich_payload
from unit._codex_plan import make_home, new_database, new_recorder, served, session

# The recorder ticks every 5 seconds: this many of them from one whole sweep to the next.
TICKS_PER_WHOLE_SWEEP = round(WHOLE_SWEEP_EVERY / timedelta(seconds=5))
# When a row was written, in which order, by how many scans: not what was recorded.
_BOOKKEEPING = {"saved_at", "seq", "measured_at", "catalog_from", "revision", "checked_at"}


@asynccontextmanager
async def database(path: Path):
    url = f"sqlite+aiosqlite:///{path}"
    await new_database(url)
    yield url
    await engine_pool.get_engine(url).dispose()


@pytest.fixture
def home(tmp_path) -> Path:
    return make_home(tmp_path / "codex")


@pytest.fixture
async def url(tmp_path):
    async with database(tmp_path / "os.db") as url:
        yield url


def append(log: Path, *lines: str) -> Path:
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as stream:
        stream.write("".join(lines))
    return log


def new_log(home: Path, thread: str, *, day: str = "2026/12/20", at: datetime | None = None) -> Path:
    """A session of one response; no hook says so."""
    at = at or utc_now() - timedelta(minutes=5)
    return append(home / "sessions" / day / f"rollout-{thread}.jsonl", session(thread, at),
                  answered(thread, 1, at))


def answered(thread: str, number: int, at: datetime | None = None) -> str:
    at = at or utc_now()
    return served(f"{thread}-{number}", at, at + timedelta(days=3), thread=thread, tokens=1000 * number)


def left_alone(home: Path, log: Path, ago: timedelta) -> None:
    """The log as last written ``ago``, in directories nothing was added to since."""
    then = time.time() - ago.total_seconds()
    os.utime(log, (then, then))
    for directory in [log.parent, *log.parent.parents]:
        if directory == home:
            break
        os.utime(directory, (then, then))


async def rows(url: str, model) -> list[dict]:
    """The rows of one table, without what says only when and how they got there."""
    async with get_session(url) as session:
        found = [{column.key: getattr(row, column.key) for column in model.__table__.columns}
                 for row in await session.scalars(select(model))]
    for row in found:
        if isinstance(row.get("payload"), dict):
            row["payload"] = {key: value for key, value in row["payload"].items() if key not in _BOOKKEEPING}
    kept = [{key: value for key, value in row.items() if key not in _BOOKKEEPING} for row in found]
    return sorted(kept, key=repr)


async def recorded(url: str) -> dict[str, list[dict]]:
    return {model.__tablename__: await rows(url, model) for model in (
        CodexUsageObservationModel, CodexUsageChargeModel, CodexUsageSourceCursorModel,
        UsageTimeBucketModel, PricingUsageBucketModel)}


async def responses(url: str) -> set[str]:
    return {row["response_id"] for row in await rows(url, CodexUsageChargeModel)}


# ---------------------------------------------------------------- the same rows as looking at every log


async def test_records_what_looking_at_every_log_each_time_does(home, url, tmp_path):
    async with database(tmp_path / "every.db") as every_url:
        every, followed = new_recorder(every_url, home), new_recorder(url, home)

        async def tick(expected: set[str]) -> None:
            await every.run_once(whole=True)
            await followed.run_once()
            assert await responses(url) == expected
            assert await recorded(url) == await recorded(every_url)

        old = new_log(home, "old", day="2026/11/01", at=utc_now() - timedelta(days=30))
        left_alone(home, old, timedelta(days=30))
        running = new_log(home, "running")
        left_alone(home, running, timedelta(minutes=5))
        await tick({"old-1", "running-1"})
        # Written to while the recorder runs, its directory as it was.
        append(running, answered("running", 2))
        await tick({"old-1", "running-1", "running-2"})
        # New sessions, one of them in a directory of its own day.
        new_log(home, "beside")
        new_log(home, "next-day", day="2026/12/21")
        now = {"old-1", "running-1", "running-2", "beside-1", "next-day-1"}
        await tick(now)
        # Codex archives a session by moving its log.
        moved = running.rename(home / "archived_sessions" / running.name)
        append(moved, answered("running", 3))
        await tick(now := now | {"running-3"})
        # Written while no recorder runs.
        await every.stop()
        await followed.stop()
        append(moved, answered("running", 4))
        new_log(home, "meanwhile")
        every, followed = new_recorder(every_url, home), new_recorder(url, home)
        await tick(now | {"running-4", "meanwhile-1"})
        await every.stop()
        await followed.stop()


async def test_a_long_quiet_session_resumed_without_hooks_is_recorded_by_the_next_whole_sweep(home, url, tmp_path):
    """The one case that got later: no hooks, quiet for longer than ``FOLLOWED_FOR``, resumed in the same file."""
    log = new_log(home, "resumed", at=utc_now() - timedelta(days=8))
    left_alone(home, log, FOLLOWED_FOR + timedelta(days=1))
    async with database(tmp_path / "every.db") as every_url:
        every, followed = new_recorder(every_url, home), new_recorder(url, home)
        await every.run_once(whole=True)
        await followed.run_once()
        append(log, answered("resumed", 2))
        await every.run_once(whole=True)
        assert await responses(every_url) == {"resumed-1", "resumed-2"}
        for _ in range(TICKS_PER_WHOLE_SWEEP - 1):
            await followed.run_once()
        assert await responses(url) == {"resumed-1"}
        await followed.run_once()
        assert await responses(url) == {"resumed-1", "resumed-2"}
        assert await recorded(url) == await recorded(every_url)
        # In use again, it is looked at every time.
        append(log, answered("resumed", 3))
        await every.run_once(whole=True)
        await followed.run_once()
        assert await responses(url) == {"resumed-1", "resumed-2", "resumed-3"}
        assert await recorded(url) == await recorded(every_url)
        await every.stop()
        await followed.stop()


async def test_a_long_quiet_session_a_hook_names_is_recorded_by_the_next_tick(home, url, tmp_path):
    log = new_log(home, "resumed", at=utc_now() - timedelta(days=8))
    left_alone(home, log, FOLLOWED_FOR + timedelta(days=1))
    recorder = new_recorder(url, home)
    await recorder.run_once()
    append(log, answered("resumed", 2))
    # Its session runs with an account's home that shares these logs, and spells the path that way.
    account = make_home(tmp_path / "account", shares=home)
    recorder.mark(str(account / log.relative_to(home)))
    await recorder.run_once()
    assert await responses(url) == {"resumed-1", "resumed-2"}
    await recorder.stop()


async def test_a_codex_hook_event_names_the_log_its_session_writes(home, url):
    """From the event as the hook script sends it, through the hook route, to the record."""
    thread = str(uuid4())
    log = new_log(home, thread, at=utc_now() - timedelta(days=8))
    left_alone(home, log, FOLLOWED_FOR + timedelta(days=1))
    recorder, repo = new_recorder(url, home), StorageRepository(db_url=url)
    translator = HookTranslator(repo, EventBus(repo))
    app = FastAPI()
    app.include_router(hooks.router)
    app.state.codex_usage_recorder = recorder
    app.dependency_overrides[get_hook_translator] = lambda: translator
    await recorder.run_once()
    append(log, answered(thread, 2))
    event = enrich_payload({"hook_event_name": "PostToolUse", "session_id": thread, "transcript_path": str(log),
                            "cwd": str(home), "tool_name": "shell"}, home / "no-state.sqlite")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        reply = await client.post("/api/hooks/event", json=event)
    assert reply.status_code == 200, reply.text
    await recorder.run_once()
    assert await responses(url) == {f"{thread}-1", f"{thread}-2"}
    assert await translator.drain(10)
    await recorder.stop()


async def test_a_reader_asking_how_complete_the_record_is_has_every_log_looked_at(home, url):
    log = new_log(home, "resumed", at=utc_now() - timedelta(days=8))
    left_alone(home, log, FOLLOWED_FOR + timedelta(days=1))
    recorder = new_recorder(url, home)
    await recorder.run_once()
    append(log, answered("resumed", 2))
    await recorder.run_once()
    asked_at = utc_now()
    coverage = await recorder.coverage(since=asked_at - timedelta(days=30), through=asked_at)
    assert coverage.complete_through >= asked_at
    assert await responses(url) == {"resumed-1", "resumed-2"}
    await recorder.stop()


async def test_a_log_added_within_the_time_step_of_its_directory_is_found(home, url):
    """A coarse clock leaves the directory's time as it was when the last listing saw it."""
    recorder = new_recorder(url, home)
    directory = new_log(home, "first").parent
    listed_at = directory.stat().st_mtime_ns
    await recorder.run_once()
    new_log(home, "second")
    os.utime(directory, ns=(listed_at, listed_at))
    await recorder.run_once()
    assert await responses(url) == {"first-1", "second-1"}
    await recorder.stop()


# ---------------------------------------------------------------- nothing changed, nothing read


async def test_ticks_that_find_nothing_changed_read_nothing_again(home, url, monkeypatch):
    old = [new_log(home, f"old-{number}", day="2026/11/01", at=utc_now() - timedelta(days=30)) for number in range(5)]
    for log in old:
        left_alone(home, log, timedelta(days=30))
    recent = new_log(home, "recent")
    left_alone(home, recent, timedelta(minutes=5))
    left_alone(home, append(home / "archived_sessions" / "rollout-archived.jsonl"), timedelta(days=30))
    recorder = new_recorder(url, home)
    await recorder.run_once()
    await recorder.run_once()  # projects what the first one recorded, and finds nothing more

    def counted(target, name: str) -> list:
        calls, original = [], getattr(target, name)

        def call(*args, **kwargs):
            calls.append(args)
            return original(*args, **kwargs)

        monkeypatch.setattr(target, name, call)
        return calls

    listed, looked_at = counted(os, "scandir"), counted(os, "stat")
    scanned = counted(codex_usage_recorder, "scan_journal_file")
    parsed = counted(codex_usage_pricer, "choose_catalog")
    projected = counted(UsageBucketStore, "project_codex")
    for _ in range(TICKS_PER_WHOLE_SWEEP - 2):
        await recorder.run_once()
    logs = {str(args[0]) for args in looked_at if str(args[0]).endswith(".jsonl")}
    assert logs == {str(recent)}
    assert not listed and not scanned and not parsed and not projected
    # The next one is whole: every directory is listed, no log is read again.
    await recorder.run_once()
    assert len(listed) == 7 and not scanned and not parsed
    await recorder.stop()


async def test_the_price_catalog_is_parsed_again_only_when_its_file_changes(home, url, tmp_path, monkeypatch):
    catalog, parsed, original = tmp_path / "catalog.json", [], codex_usage_pricer.choose_catalog

    def choose():
        parsed.append(catalog.read_bytes())
        return original()

    def put(version: str) -> None:
        catalog.write_text(catalog_text(bundled_catalog().model_copy(update={"version": version})))

    async def in_use() -> list[str]:
        periods = await rows(url, PricingCatalogPeriodModel)
        return [period["payload"]["version"] for period in sorted(periods, key=lambda row: row["in_use_from"])]

    monkeypatch.setenv("AITEAM_PRICING_CATALOG", str(catalog))
    monkeypatch.setattr(codex_usage_pricer, "choose_catalog", choose)
    recorder = new_recorder(url, home)
    put("one")
    for _ in range(3):
        await recorder.run_once()
    assert len(parsed) == 1
    put("the second")
    for _ in range(3):
        await recorder.run_once()
    assert len(parsed) == 2 and await in_use() == ["one", "the second"]
    # An unreadable one is tried again each time, the last read staying in use.
    catalog.write_text("{")
    for _ in range(2):
        await recorder.run_once()
    assert len(parsed) == 4 and await in_use() == ["one", "the second"]
    put("third")
    await recorder.run_once()
    assert await in_use() == ["one", "the second", "third"]
    await recorder.stop()


# ---------------------------------------------------------------- what the account monitor asks


@asynccontextmanager
async def running(url: str, home: Path):
    """The recorder as the API runs it, its first tick under way."""
    recorder: CodexUsageRecorder = new_recorder(url, home)
    await recorder.start()
    await asyncio.sleep(0)
    try:
        yield recorder
    finally:
        await recorder.stop()


async def test_activity_is_the_newest_write_among_the_logs_as_last_seen(home, url, monkeypatch):
    archived = home / "archived_sessions" / "rollout-archived.jsonl"
    new_log(home, "running")
    append(archived, session("archived", utc_now()))
    append(home / "sessions" / "2026" / "12" / "20" / "notes.txt", "not a log")
    elsewhere = append(home / "elsewhere.jsonl", "{}\n")
    (home / "sessions" / "link.jsonl").symlink_to(elsewhere)
    newest = utc_now() - timedelta(minutes=10)
    for path, at in ((archived, newest), (home / "sessions" / "2026" / "12" / "20" / "rollout-running.jsonl",
                                          newest - timedelta(hours=1))):
        os.utime(path, (at.timestamp(), at.timestamp()))
    async with running(url, home) as recorder:
        # The answer waits for the first tick instead of being unknown.
        assert await recorder.active_since(newest - timedelta(seconds=1)) is True
        monkeypatch.setattr(os, "scandir", None)  # answered from what the tick found
        assert await recorder.active_since(newest) is False


async def test_activity_is_unknown_while_no_tick_vouches_for_it(home, url, monkeypatch):
    long_ago = utc_now() - timedelta(days=1)
    stopped = new_recorder(url, home)
    await stopped.run_once()
    assert await stopped.active_since(long_ago) is None
    async with running(url, home / "no-such-home") as recorder:
        assert await recorder.active_since(long_ago) is None
    async with running(url, home) as recorder:
        assert await recorder.active_since(long_ago) is False
        monkeypatch.setattr(codex_usage_schedule, "WHOLE_SWEEP_EVERY", timedelta(0))  # its ticks fail since
        assert await recorder.active_since(long_ago) is None


@pytest.mark.skipif(os.name == "nt" or getattr(os, "geteuid", lambda: 1)() == 0,
                    reason="needs a directory this user cannot list")
async def test_activity_is_unknown_when_a_directory_cannot_be_listed(home, url):
    locked = new_log(home, "locked").parent
    left_alone(home, locked / "rollout-locked.jsonl", timedelta(days=2))
    locked.chmod(0)
    try:
        async with running(url, home) as recorder:
            assert await recorder.active_since(utc_now() - timedelta(days=1)) is None
    finally:
        locked.chmod(0o755)
