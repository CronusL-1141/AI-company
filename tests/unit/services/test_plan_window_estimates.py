"""A plan window's dollars, from session logs several accounts share to the account page (task 203a103f)."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy.exc import OperationalError

from aiteam.clock import utc_now
from aiteam.services import codex_usage_recorder as recorder_module
from aiteam.services.codex_usage_sources import source_id
from aiteam.services.pricing import load_catalog
from aiteam.storage.account_usage import AccountUsageRepository
from aiteam.storage.codex_usage_charges import CodexUsageChargeRepository
from aiteam.storage.codex_usage_journal import CodexUsageJournalRepository
from aiteam.types import PricingPlanAnchorReset

from .._codex_plan import (
    WEEK,
    WEEK_MS,
    account_key,
    dollars,
    new_database,
    new_recorder,
    observe,
    page,
    quota,
    response,
    served,
    session,
    two_accounts_in_one_log_directory,
    write,
)

FIRST, SECOND = account_key("first"), account_key("second")


@pytest_asyncio.fixture
async def shared(tmp_path):
    async with two_accounts_in_one_log_directory(tmp_path) as state:
        yield state


def two_accounts_logs(state) -> None:
    """Both accounts at work, one window switched from the first to the second while open."""
    ago = lambda minutes: state.now - timedelta(minutes=minutes)  # noqa: E731
    write(state.sessions / "one.jsonl", session("one", ago(300)),
          served("first-a", ago(290), state.first, thread="one", tokens=1000),
          served("first-b", ago(280), state.first + timedelta(seconds=3), thread="one", tokens=2000))
    write(state.sessions / "two.jsonl", session("two", ago(200)),
          served("second-a", ago(190), state.second, thread="two", tokens=10_000))
    write(state.sessions / "switched.jsonl", session("switched", ago(150)),
          served("first-c", ago(140), state.first, thread="switched", tokens=4000),
          served("second-b", ago(130), state.second, thread="switched", tokens=20_000))
    write(state.default / "archived_sessions" / "old.jsonl", session("old", ago(2000)),
          served("first-d", ago(1990), state.first, thread="old", tokens=8000))


async def observations(url: str) -> list[tuple]:
    with sqlite3.connect(url.removeprefix("sqlite+aiosqlite:///")) as db:
        return db.execute("SELECT observation_id, seq, source_id, payload FROM codex_usage_observations "
                          "ORDER BY seq").fetchall()


async def test_every_home_sharing_the_logs_records_the_same_files_and_the_same_amounts(shared):
    two_accounts_logs(shared)
    results = []
    for home in shared.homes:
        database = shared.tmp / f"{home.name.strip('.')}.db"
        url = f"sqlite+aiosqlite:///{database}"
        await new_database(url)
        await observe(url, FIRST, 30, shared.first)
        await observe(url, SECOND, 60, shared.second)
        recorder = new_recorder(url, home)
        estimates = [(await page(url, recorder, key))[0] for key in (FIRST, SECOND)]
        assert recorder.last_result["source_errors"] == 0
        recorded = [(row[0], row[2]) for row in await observations(url)]
        results.append((recorded, [(item["status"], item["delta_usd"], item["estimated_total_usd"],
                                    item["priced_request_count"]) for item in estimates]))
        await recorder.stop()
    assert len(results[0][0]) == 12  # six responses, each with its count
    assert results[0] == results[1] == results[2]
    assert Decimal(results[0][1][0][1]) == dollars([1000, 2000, 4000, 8000])
    assert Decimal(results[0][1][1][1]) == dollars([10_000, 20_000])


async def test_a_service_restarted_from_another_home_records_nothing_twice(shared):
    two_accounts_logs(shared)
    await observe(shared.url, FIRST, 30, shared.first)
    before = None
    for home in (shared.homes[0], shared.homes[1], shared.homes[2], shared.homes[0]):
        recorder = new_recorder(shared.url, home)
        (estimate,) = await page(shared.url, recorder, FIRST)
        await recorder.stop()
        after = await observations(shared.url), estimate["delta_usd"]
        assert before is None or after == before, home
        before = after


async def test_two_accounts_at_work_in_one_directory_each_get_their_own(shared):
    two_accounts_logs(shared)
    await observe(shared.url, FIRST, 30, shared.first)
    await observe(shared.url, SECOND, 60, shared.second)
    recorder = new_recorder(shared.url, shared.homes[1])  # the first account's home
    (first,) = await page(shared.url, recorder, FIRST)
    (second,) = await page(shared.url, recorder, SECOND)
    assert (first["status"], second["status"]) == ("estimated", "estimated")
    assert Decimal(first["delta_usd"]) == dollars([1000, 2000, 4000, 8000])
    assert Decimal(first["estimated_total_usd"]) == Decimal(first["delta_usd"]) * 100 / 30
    assert Decimal(second["delta_usd"]) == dollars([10_000, 20_000])
    assert Decimal(second["estimated_total_usd"]) == Decimal(second["delta_usd"]) * 100 / 60
    assert first["unattributed_request_count"] == second["unattributed_request_count"] == 0
    # Counting starts where nothing was used yet: the window's own start.
    assert first["start_snapshot_id"] is None and first["delta_used_percent"] == 30
    await recorder.stop()


async def test_requests_no_one_account_can_claim_are_counted_apart(shared):
    ago = lambda minutes: shared.now - timedelta(minutes=minutes)  # noqa: E731
    stranger = shared.now + timedelta(days=3)
    write(shared.sessions / "mixed.jsonl", session("mixed", ago(100)),
          served("known", ago(90), shared.first, thread="mixed"),
          served("another-account", ago(80), stranger, thread="mixed", tokens=50_000),
          served("no-window", ago(70), None, thread="mixed", tokens=60_000))
    write(shared.sessions / "gateway.jsonl", session("gateway", ago(60), provider="some-gateway"),
          served("not-a-plan", ago(50), None, thread="gateway", tokens=70_000))
    await observe(shared.url, FIRST, 10, shared.first)
    recorder = new_recorder(shared.url, shared.default)
    (estimate,) = await page(shared.url, recorder, FIRST)
    assert Decimal(estimate["delta_usd"]) == dollars([1000])
    assert estimate["unattributed_request_count"] == 2

    # Two accounts whose windows reset together cannot be told apart: neither gets the request.
    await observe(shared.url, SECOND, 10, shared.first + timedelta(seconds=10))
    await observe(shared.url, FIRST, 11, shared.first)
    (estimate,) = await page(shared.url, recorder, FIRST)
    assert estimate["status"] == "unavailable" and estimate["estimated_total_usd"] is None
    assert estimate["unattributed_request_count"] == 3
    await recorder.stop()


async def test_a_count_without_a_window_ends_its_response_and_the_next_one_keeps_its_own(shared):
    """The next count may be another account's: the window it states is of the response before it only."""
    ago = lambda seconds: shared.now - timedelta(seconds=seconds)  # noqa: E731
    write(shared.sessions / "main.jsonl", session("main", ago(900)),
          served("no-window", ago(600), None, thread="main", tokens=50_000),
          served("next", ago(594), shared.first, thread="main", tokens=2000),
          response("cut-off", ago(300), thread="main", tokens=70_000),  # its count states a window of no length
          quota(ago(299), shared.first, tokens=70_000, minutes=0),
          served("last", ago(292), shared.second, thread="main", tokens=4000))
    await observe(shared.url, FIRST, 10, shared.first)
    await observe(shared.url, SECOND, 10, shared.second)
    recorder = new_recorder(shared.url, shared.default)
    for key, tokens in ((FIRST, 2000), (SECOND, 4000)):
        (estimate,) = await page(shared.url, recorder, key)
        assert Decimal(estimate["delta_usd"]) == dollars([tokens])
        assert (estimate["priced_request_count"], estimate["unattributed_request_count"]) == (1, 2)
    await recorder.stop()


async def test_a_replayed_parent_does_not_take_over_the_log_it_is_replayed_into(shared):
    """A fork's log opens with its own thread, then repeats its parent's lines, the parent's first one included."""
    ago = lambda minutes: shared.now - timedelta(minutes=minutes)  # noqa: E731
    write(shared.sessions / "fork.jsonl", session("child", ago(50), forked_from_id="parent"),
          session("parent", ago(50)), response("inherited", ago(90), thread="parent", tokens=50_000),
          served("own", ago(40), shared.first, thread="child", tokens=2000))
    await observe(shared.url, FIRST, 10, shared.first)
    recorder = new_recorder(shared.url, shared.default)
    (estimate,) = await page(shared.url, recorder, FIRST)
    assert Decimal(estimate["delta_usd"]) == dollars([2000])
    assert (estimate["priced_request_count"], estimate["unattributed_request_count"]) == (1, 0)
    await recorder.stop()


# ---------------------------------------------------------------- incomplete is never an amount


async def test_logs_still_being_read_give_no_amount_and_say_how_much_is_left(shared, monkeypatch):
    two_accounts_logs(shared)
    await observe(shared.url, FIRST, 30, shared.first)
    recorder = new_recorder(shared.url, shared.homes[1])
    real = recorder_module.scan_journal_file

    def unreadable_one(path, *args, **kwargs):
        if path.name == "one.jsonl":
            raise PermissionError("synthetic")
        return real(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(recorder_module, "scan_journal_file", unreadable_one)
        (estimate,) = await page(shared.url, recorder, FIRST)
    assert (estimate["status"], estimate["reason_code"]) == ("unavailable", "local_usage_incomplete")
    assert estimate["estimated_total_usd"] is None and estimate["delta_usd"] is None
    assert estimate["used_percent"] == 30
    assert estimate["pending_file_count"] == 1
    assert estimate["pending_bytes"] == (shared.sessions / "one.jsonl").stat().st_size
    (estimate,) = await page(shared.url, recorder, FIRST)  # readable again
    assert estimate["status"] == "estimated" and estimate["pending_file_count"] is None
    await recorder.stop()


async def test_a_tick_under_way_or_cut_short_is_not_taken_for_a_finished_one(shared, monkeypatch):
    """The files are listed before they are read: between the two, nothing is known to be recorded."""
    two_accounts_logs(shared)
    await observe(shared.url, FIRST, 30, shared.first)
    recorder = new_recorder(shared.url, shared.default)
    meanwhile = []
    real = recorder_module.scan_journal_file

    def look_while_reading(*args, **kwargs):
        meanwhile.append(recorder._coverage(shared.first - WEEK))
        return real(*args, **kwargs)

    async def locked(batch):
        raise OperationalError("commit", {}, Exception("database is locked"))

    with monkeypatch.context() as patch:
        patch.setattr(recorder_module, "scan_journal_file", look_while_reading)
        patch.setattr(recorder._repository, "commit_batch", locked)
        (estimate,) = await page(shared.url, recorder, FIRST)
    assert meanwhile and all(item.complete_through is None for item in meanwhile)
    assert (estimate["status"], estimate["reason_code"]) == ("unavailable", "local_usage_incomplete")
    (estimate,) = await page(shared.url, recorder, FIRST)
    assert estimate["status"] == "estimated" and estimate["priced_request_count"] == 4
    await recorder.stop()


async def test_a_home_without_logs_a_missing_recorder_and_an_unused_account_are_no_zero(shared, tmp_path):
    two_accounts_logs(shared)
    third = account_key("third")
    await observe(shared.url, third, 40, shared.now + timedelta(days=1))
    bare = tmp_path / "bare"
    bare.mkdir()
    recorder = new_recorder(shared.url, bare)
    cases = [(await page(shared.url, recorder, third))[0], (await page(shared.url, None, third))[0]]
    await recorder.stop()
    recorder = new_recorder(shared.url, shared.default)
    cases.append((await page(shared.url, recorder, third))[0])
    await recorder.stop()
    assert [(item["status"], item["reason_code"]) for item in cases] == [
        ("unavailable", "local_usage_unavailable"),  # no log directory in that home
        ("unavailable", "local_usage_incomplete"),  # nobody can say how far the logs were read
        ("unavailable", "local_usage_unavailable"),  # read to the end, nothing of this account
    ]
    assert all(item["estimated_total_usd"] is None and item["delta_usd"] is None for item in cases)


async def test_a_directory_that_cannot_be_listed_is_not_an_empty_one(shared):
    two_accounts_logs(shared)
    await observe(shared.url, FIRST, 30, shared.first)
    recorder = new_recorder(shared.url, shared.default)
    closed = shared.default / "sessions" / "2026"
    if os.geteuid() == 0:
        pytest.skip("root lists any directory")
    closed.chmod(0)
    try:
        (estimate,) = await page(shared.url, recorder, FIRST)
    finally:
        closed.chmod(0o755)
    assert (estimate["status"], estimate["reason_code"]) == ("unavailable", "local_usage_incomplete")
    await recorder.stop()


# ---------------------------------------------------------------- the session in use comes first


async def test_a_session_in_use_is_read_before_the_history_and_history_does_not_hold_back_the_amount(
    shared, monkeypatch,
):
    """One slice per tick, and a long session behind many old files."""
    old = (shared.now - timedelta(days=30)).timestamp()
    for number in range(40):
        path = write(shared.default / "archived_sessions" / f"old-{number:02}.jsonl",
                     session(f"old-{number}", shared.now - timedelta(days=30)), "x" * 20_000 + "\n")
        os.utime(path, (old, old))
    long = write(shared.sessions / "zz-long.jsonl", session("long", shared.now - timedelta(hours=4)))
    ids = [f"long-{number}" for number in range(300)]
    write(long, *(served(name, shared.now - timedelta(hours=3) + timedelta(seconds=index), shared.first, thread="long")
                  for index, name in enumerate(ids)))
    await observe(shared.url, FIRST, 50, shared.first)
    recorder = new_recorder(shared.url, shared.default)
    read, spent = [], [0]
    real = recorder_module.scan_journal_file

    def read_one_slice(path, *args, **kwargs):
        read.append(path.name)
        spent[0] += 3600  # the tick's time is over once this slice is in
        return real(path, *args, **{**kwargs, "max_bytes": 64 * 1024})

    monkeypatch.setattr(recorder_module, "scan_journal_file", read_one_slice)
    monkeypatch.setattr(recorder_module, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + spent[0]))
    size = long.stat().st_size
    await recorder.run_once()
    while recorder._schedule.coverage(shared.first - WEEK).pending_files:
        assert len(read) < 60
        await recorder.run_once()
    assert set(read) == {"zz-long.jsonl"} and len(read) >= size // (64 * 1024)
    assert recorder._schedule.next_due(set()).path.name.startswith("old-")  # history is still waiting
    (estimate,) = await page(shared.url, recorder, FIRST)
    assert estimate["status"] == "estimated" and estimate["priced_request_count"] == 300
    assert size in [cursor.offset for cursor in await CodexUsageJournalRepository(shared.url).list_cursors()]
    await recorder.stop()


async def test_unchanged_files_are_not_opened_again_by_the_next_tick_or_the_next_start(shared, monkeypatch):
    two_accounts_logs(shared)
    first = new_recorder(shared.url, shared.default)
    assert (await first.run_once())["files_checked"] == 4
    assert (await first.run_once())["files_checked"] == 0
    await first.stop()
    restarted = new_recorder(shared.url, shared.homes[2])
    assert (await restarted.run_once())["files_checked"] == 0
    write(shared.sessions / "two.jsonl", served("second-c", shared.now, shared.second, thread="two"))
    result = await restarted.run_once()
    assert (result["files_checked"], result["observations_seen"]) == (1, 2)
    await restarted.stop()


def test_a_file_keeps_its_identity_when_the_machine_numbers_its_volumes_anew():
    """macOS gives a volume another device number at each boot; that used to start every log over."""
    before = SimpleNamespace(st_dev=16777231, st_ino=708209, st_birthtime=1784008516.5)
    after = SimpleNamespace(st_dev=16777234, st_ino=708209, st_birthtime=1784008516.5)
    assert source_id("0" * 64, before) == source_id("0" * 64, after)
    other = SimpleNamespace(st_dev=16777231, st_ino=708210, st_birthtime=1784008516.5)
    assert source_id("0" * 64, before) != source_id("0" * 64, other)


# ---------------------------------------------------------------- upgrade, copies, starting points


async def test_usage_recorded_before_windows_were_kept_is_completed_by_new_rows_only(shared):
    """The state an older version leaves: facts, and cursors that know nothing of files or windows."""
    two_accounts_logs(shared)
    await observe(shared.url, FIRST, 30, shared.first)
    recorder = new_recorder(shared.url, shared.default)
    (expected,) = await page(shared.url, recorder, FIRST)
    await recorder.stop()
    facts = await observations(shared.url)
    with sqlite3.connect(shared.path) as db:
        db.execute("DELETE FROM codex_usage_charges")
        for source, payload in db.execute("SELECT source_id, payload FROM codex_usage_source_cursors").fetchall():
            older = {key: value for key, value in json.loads(payload).items()
                     if key not in ("source_size", "source_mtime_ns")}
            older["source_id"] = old_id = f"{int(source, 16) ^ 1:064x}"  # identified with the device number then
            del older["context"]["awaiting_window"]
            db.execute("UPDATE codex_usage_source_cursors SET source_id = ?, payload = ? WHERE source_id = ?",
                       (old_id, json.dumps(older), source))
    recorder = new_recorder(shared.url, shared.homes[1])
    (estimate,) = await page(shared.url, recorder, FIRST)
    assert estimate["delta_usd"] == expected["delta_usd"] and estimate["status"] == "estimated"
    assert await observations(shared.url) == facts  # byte for byte
    await recorder.stop()


async def test_copies_rewrites_late_lines_and_a_chosen_start_count_each_request_once(shared):
    at = lambda minutes: shared.now - timedelta(minutes=60 - minutes)  # noqa: E731
    main = write(shared.sessions / "main.jsonl", session("main", at(0)),
                 served("a", at(5), shared.first, thread="main"))
    recorder = new_recorder(shared.url, shared.default)
    await observe(shared.url, FIRST, 21, shared.first, at=at(10))
    assert Decimal((await page(shared.url, recorder, FIRST))[0]["delta_usd"]) == dollars([1000])
    anchor = await AccountUsageRepository(shared.url).reset_plan_anchor(
        FIRST, PricingPlanAnchorReset(limit_id="codex", window_duration_ms=WEEK_MS))
    assert anchor.observed_at == at(10)

    # "b" happened before the chosen start but is written only now; "c" after it. The log is then
    # rewritten, a fork replays "a", and a resumed copy repeats "c".
    b, c = (served(name, at(minute), shared.first, thread="main") for name, minute in (("b", 8), ("c", 15)))
    main.write_text(session("main", at(0), cwd="/rewritten")
                    + served("a", at(5), shared.first, thread="main") + b + c)
    write(shared.sessions / "fork.jsonl", session("fork", at(20), parent_thread_id="main"),
          response("a", at(5), thread="main"), quota(at(21), shared.second))
    write(shared.default / "archived_sessions" / "resumed.jsonl", session("main", at(0), cwd="/resumed"), c)
    await recorder.run_once()
    await observe(shared.url, FIRST, 25, shared.first, at=at(30))
    (estimate,) = await page(shared.url, recorder, FIRST)
    assert (estimate["start_snapshot_id"], estimate["delta_used_percent"]) == (anchor.snapshot_id, 4)
    assert Decimal(estimate["delta_usd"]) == dollars([1000]) and estimate["priced_request_count"] == 1  # "c" alone

    # A window that replaces it early starts from its own beginning, not from the chosen start.
    # A response that still states the old window just after the change belongs to that one.
    following = at(35) + WEEK
    write(main, served("late", at(36), shared.first, thread="main", tokens=9000),
          served("d", at(40), following, thread="main", tokens=3000))
    await recorder.run_once()
    await observe(shared.url, FIRST, 2, following, at=at(50))
    (estimate,) = await page(shared.url, recorder, FIRST)
    assert estimate["start_snapshot_id"] is None and Decimal(estimate["delta_usd"]) == dollars([3000])
    assert estimate["unattributed_request_count"] == 0
    await recorder.stop()


async def test_a_percentage_that_fell_within_its_window_counts_from_there(shared):
    """A plan upgrade halves the percentage of usage already made; the window keeps its reset time."""
    at = lambda minutes: shared.now - timedelta(minutes=60 - minutes)  # noqa: E731
    write(shared.sessions / "main.jsonl", session("main", at(0)),
          *(served(name, at(minute), shared.first, thread="main", tokens=tokens)
            for name, minute, tokens in (("a", 5, 1000), ("b", 25, 2000), ("c", 45, 4000))))
    await observe(shared.url, FIRST, 70, shared.first, at=at(10))
    chosen = await AccountUsageRepository(shared.url).reset_plan_anchor(
        FIRST, PricingPlanAnchorReset(limit_id="codex", window_duration_ms=WEEK_MS))
    fallen = await observe(shared.url, FIRST, 36, shared.first + timedelta(seconds=2), at=at(40))
    await observe(shared.url, FIRST, 80, shared.first, at=at(50))  # past the chosen percentage again
    recorder = new_recorder(shared.url, shared.default)
    (estimate,) = await page(shared.url, recorder, FIRST)
    assert (estimate["start_snapshot_id"], estimate["delta_used_percent"]) == (fallen.snapshot_id, 44)
    assert Decimal(estimate["delta_usd"]) == dollars([4000])
    later = await observe(shared.url, FIRST, 81, shared.first, at=at(55))  # choosing again moves past it
    anchor = await AccountUsageRepository(shared.url).reset_plan_anchor(
        FIRST, PricingPlanAnchorReset(limit_id="codex", window_duration_ms=WEEK_MS))
    assert (anchor.snapshot_id, anchor.revision) == (later.snapshot_id, chosen.revision + 1)
    (estimate,) = await page(shared.url, recorder, FIRST)
    assert (estimate["status"], estimate["start_snapshot_id"]) == ("collecting", later.snapshot_id)
    await recorder.stop()


async def test_a_five_hour_window_and_the_weekly_one_are_both_estimated(shared):
    """Plans with a five-hour window state both windows with each response."""
    five_hours = shared.now + timedelta(hours=2)
    write(shared.sessions / "both.jsonl", session("both", shared.now - timedelta(days=1)),
          response("yesterday", shared.now - timedelta(hours=20), thread="both", tokens=7000),
          quota(shared.now - timedelta(hours=20) + timedelta(seconds=1), five_hours - timedelta(hours=20), tokens=7000,
                minutes=300, also=(10_080, shared.first)),
          response("today", shared.now - timedelta(hours=1), thread="both", tokens=2000),
          quota(shared.now - timedelta(hours=1) + timedelta(seconds=1), five_hours, tokens=2000, minutes=300,
                also=(10_080, shared.first)))
    moment = utc_now()
    await observe(shared.url, FIRST, 50, five_hours, at=moment, duration_ms=5 * 3600 * 1000)
    await observe(shared.url, FIRST, 10, shared.first, at=moment)
    recorder = new_recorder(shared.url, shared.default)
    short, week = await page(shared.url, recorder, FIRST)
    assert (short["window_duration_ms"], Decimal(short["delta_usd"])) == (5 * 3600 * 1000, dollars([2000]))
    assert (week["window_duration_ms"], Decimal(week["delta_usd"])) == (WEEK_MS, dollars([7000, 2000]))
    await recorder.stop()


# ---------------------------------------------------------------- prices


async def test_usage_without_a_price_is_named_and_never_reads_as_spent_nothing(shared, monkeypatch, tmp_path):
    packaged = load_catalog().model_dump(mode="json")
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps({**packaged, "version": "before", "records": [
        record for record in packaged["records"] if not record["model"].startswith("gpt-6.2-")]}), encoding="utf-8")
    monkeypatch.setenv("AITEAM_PRICING_CATALOG", str(path))
    write(shared.sessions / "new.jsonl", session("new", shared.now - timedelta(hours=1)),
          served("unknown-then", shared.now - timedelta(minutes=50), shared.first, thread="new", model="gpt-6.2-sol"),
          served("spark", shared.now - timedelta(minutes=45), shared.first, thread="new", model="gpt-5.3-codex-spark"))
    await observe(shared.url, FIRST, 5, shared.first)
    recorder = new_recorder(shared.url, shared.default)
    (estimate,) = await page(shared.url, recorder, FIRST)
    assert (estimate["status"], estimate["reason_code"], estimate["estimated_total_usd"]) == (
        "unavailable", "pricing_incomplete", None)
    # The separately metered model is neither priced, nor named, nor counted as someone else's.
    assert (estimate["unpriced_models"], estimate["unpriced_request_count"]) == (["gpt-6.2-sol"], 1)
    assert (estimate["priced_request_count"], estimate["unattributed_request_count"]) == (0, 0)
    write(shared.sessions / "new.jsonl",
          served("known", shared.now - timedelta(minutes=40), shared.first, thread="new", tokens=3000))
    await observe(shared.url, FIRST, 6, shared.first)
    (estimate,) = await page(shared.url, recorder, FIRST)
    assert (estimate["status"], estimate["reason_code"]) == ("estimated", "pricing_incomplete")
    assert Decimal(estimate["delta_usd"]) == dollars([3000]) and estimate["unpriced_models"] == ["gpt-6.2-sol"]
    await recorder.stop()


async def test_an_expired_or_unused_window_is_settled_without_reading_usage(shared, monkeypatch):
    monkeypatch.setattr(CodexUsageChargeRepository, "window_usage", None)
    await observe(shared.url, FIRST, 70, shared.now - timedelta(hours=1), at=shared.now - timedelta(hours=2))
    assert (await page(shared.url, None, FIRST))[0]["status"] == "expired"
    await observe(shared.url, SECOND, 0, shared.second)
    (estimate,) = await page(shared.url, None, SECOND)
    assert (estimate["status"], estimate["delta_usd"]) == ("collecting", None)
    await observe(shared.url, SECOND, 30, shared.second, at=utc_now() + timedelta(hours=1))  # the clock went back
    (estimate,) = await page(shared.url, None, SECOND)
    assert (estimate["status"], estimate["used_percent"]) == ("unavailable", None)
    await observe(shared.url, FIRST, 17, shared.first, limit_id="codex_bengalfox")
    (estimate,) = await page(shared.url, None, FIRST)
    assert (estimate["reason_code"], estimate["used_percent"]) == ("bucket_activity_unattributed", 17)


def test_the_fixture_layout_is_links_below_homes_of_their_own(shared):
    default, *accounts = shared.homes
    for home in accounts:
        assert (home / "sessions").is_symlink() and (home / "archived_sessions").is_symlink()
        assert not (home / "auth.json").is_symlink() and not (home / "config.toml").is_symlink()
        assert (home / "sessions").resolve() == (default / "sessions").resolve()
