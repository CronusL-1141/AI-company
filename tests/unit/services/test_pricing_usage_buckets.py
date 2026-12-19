"""What each session cost in each quarter hour: the sums of the settled prices (task 5d463ec0).

From session log to database: the production recorder reads, prices and adds up. Every
assertion reads the database file on a connection of its own, after the writer's are closed.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from typing import NamedTuple
from uuid import uuid4

import pytest

from aiteam.storage import codex_usage_charges as charge_store
from aiteam.storage.engine_pool import engine_pool
from aiteam.sync import context as sync_context
from aiteam.usage_tally import bucket_of

from .._codex_plan import exec_run, launched_fast, new_database, new_recorder, response, served, session, write

NEW_MODEL = "codex-model-x"  # a model only some of the catalogs here know
USD = 10**12


class Cell(NamedTuple):
    amount: int | None  # 10^-12 dollars
    priced: int
    assumed: int


async def reopened(state) -> sqlite3.Connection:
    """The database as another process finds it, the writer's connections closed."""
    await engine_pool.get_engine(state.url).dispose()
    return sqlite3.connect(f"file:{state.path}?mode=ro", uri=True)


async def cells(state) -> dict[tuple[str, int, str, str], Cell]:
    db = await reopened(state)
    try:
        return {tuple(row[:4]): Cell(*row[4:]) for row in db.execute(
            "SELECT source_id, bucket_epoch, model, service_tier, amount_pico_usd, priced_requests, "
            "assumed_tier_requests FROM pricing_usage_buckets ORDER BY 1, 2, 3, 4")}
    finally:
        db.close()


@pytest.mark.parametrize("role, origins", [("center", ("desk",)), ("edge", ("", "desk"))])
async def test_a_sync_node_settles_several_quarters_in_one_pass(shared, clock, prices, role, origins):
    """A batch crossing a quarter boundary must not stay pending after a retryable SQL error."""
    prices("only", gpt_6_astra="10")
    start = shared.now - timedelta(hours=3)
    later = start + timedelta(minutes=15)
    write(shared.sessions / "desk.jsonl", session("desk-thread", start),
          served("first", start, shared.first, thread="desk-thread", tokens=1000),
          served("second", later, shared.first, thread="desk-thread", tokens=2000))
    sync_context.set_process_node("desk", role, own_origins=origins)
    try:
        recorder = new_recorder(shared.url, shared.default)
        try:
            await recorder.run_once()
        finally:
            await recorder.stop()
        assert await charges(shared) == {"first": ("priced", USD // 100), "second": ("priced", USD // 50)}
        assert await cells(shared) == {
            ("desk-thread", bucket_of(start), "gpt-6-astra", "default"): Cell(USD // 100, 1, 0),
            ("desk-thread", bucket_of(later), "gpt-6-astra", "default"): Cell(USD // 50, 1, 0),
        }
    finally:
        sync_context.set_process_node("", "standalone")


async def test_a_priced_response_is_in_the_sum_of_its_session_and_quarter_hour(shared, clock, prices):
    quarter = datetime.fromtimestamp(bucket_of(shared.now) - 3 * 3600, tz=shared.now.tzinfo)
    prices("only", gpt_6_astra="10", **{NEW_MODEL: "4"})
    write(shared.sessions / "main.jsonl", session("main", quarter),
          served("a", quarter, shared.first, thread="main", tokens=1000),
          served("b", quarter + timedelta(minutes=14, seconds=59, microseconds=999_900), shared.first, thread="main",
                 tokens=2000),
          served("next-quarter", quarter + timedelta(minutes=15), shared.first, thread="main", tokens=3000),
          served("fast", quarter + timedelta(minutes=1), shared.first, thread="main", tokens=1000, tier="fast"),
          served("untold", quarter + timedelta(minutes=2), shared.first, thread="main", tokens=1000, tier=None))
    write(shared.sessions / "other.jsonl", session("other", quarter),
          served("c", quarter, shared.second, thread="other", tokens=1000, model=NEW_MODEL))
    recorder = new_recorder(shared.url, shared.default)
    await recorder.run_once()
    await recorder.stop()
    first, second = bucket_of(quarter), bucket_of(quarter) + 900
    assert await cells(shared) == {
        ("main", first, "gpt-6-astra", "default"): Cell(3 * USD // 100, 2, 0),
        ("main", first, "gpt-6-astra", "fast"): Cell(2 * USD // 100, 1, 0),
        ("main", first, "gpt-6-astra", ""): Cell(USD // 100, 1, 1),  # as the usage row: the log states no tier
        ("main", second, "gpt-6-astra", "default"): Cell(3 * USD // 100, 1, 0),
        ("other", first, NEW_MODEL, "default"): Cell(4 * USD // 1000, 1, 0),
    }
    db = await reopened(shared)
    try:
        summed = db.execute("SELECT sum(amount_pico_usd), sum(priced_requests) FROM pricing_usage_buckets").fetchall()
        assert summed == db.execute("SELECT sum(amount_pico_usd), count(*) FROM codex_usage_charges").fetchall()
        # The same cells as the usage ledger's, which counts the journal by itself.
        key = "source_id, bucket_epoch, model, service_tier"
        assert db.execute(f"SELECT {key}, priced_requests FROM pricing_usage_buckets ORDER BY {key}").fetchall() == (
            db.execute(f"SELECT {key}, requests FROM usage_time_buckets ORDER BY {key}").fetchall())
    finally:
        db.close()


async def total(state) -> Cell:
    """All cells together, for a log whose responses may straddle a quarter hour."""
    found = (await cells(state)).values()
    amounts = [cell.amount for cell in found if cell.amount is not None]
    return Cell(sum(amounts) if amounts else None, sum(cell.priced for cell in found),
                sum(cell.assumed for cell in found))


# ---------------------------------------------------------------- an amount that changes


async def test_the_sum_follows_when_a_later_catalog_has_the_price(shared, clock, prices):
    prices("lacks it", gpt_6_astra="10")
    write(shared.sessions / "main.jsonl", session("main", shared.now - timedelta(hours=5)),
          *(served(name, shared.now - timedelta(minutes=200), shared.first, thread="main", tokens=1000, model=model)
            for name, model in (("known", "gpt-6-astra"), ("new-1", NEW_MODEL), ("new-2", NEW_MODEL))))
    recorder = new_recorder(shared.url, shared.default)
    await recorder.run_once()
    assert await total(shared) == Cell(USD // 100, 1, 0)
    before = {key: cell for key, cell in (await cells(shared)).items() if key[2] == "gpt-6-astra"}

    clock.now = shared.now - timedelta(minutes=100)
    prices("has it", gpt_6_astra="99", **{NEW_MODEL: "7"})
    await recorder.run_once()
    after = await cells(shared)
    assert [cell for key, cell in after.items() if key[2] == NEW_MODEL] == [Cell(14 * USD // 1000, 2, 0)]
    assert {key: after[key] for key in before} == before  # settled at 10, and stays so

    clock.now = shared.now - timedelta(minutes=50)
    prices("changed both", gpt_6_astra="1", **{NEW_MODEL: "1"})
    await recorder.run_once()
    assert await cells(shared) == after
    await recorder.stop()


async def test_the_sum_follows_when_a_launch_names_the_tier(shared, clock, prices):
    prices("only", gpt_6_astra="10")
    asked, unknown = str(uuid4()), str(uuid4())
    made_at = shared.now - timedelta(minutes=50)
    for thread in (asked, unknown):
        exec_run(shared, thread, f"run-{thread}", made_at)
    clock.now = made_at + timedelta(minutes=5)
    recorder = new_recorder(shared.url, shared.default)
    await recorder.run_once()
    key = (bucket_of(made_at), "gpt-6-astra", "")
    assert await cells(shared) == {(thread, *key): Cell(USD // 100, 1, 1) for thread in sorted((asked, unknown))}

    await launched_fast(shared, asked, made_at)
    recorder._pricer._launches_checked = None  # the next check is due
    await recorder.run_once()
    assert await cells(shared) == {(asked, *key): Cell(2 * USD // 100, 1, 0), (unknown, *key): Cell(USD // 100, 1, 1)}
    await recorder.stop()


async def test_the_sum_follows_when_what_waited_is_priced(shared, clock, prices, monkeypatch):
    """Recorded first, priced on a later tick: until then there is no cell, not one of 0 dollars."""
    prices("only", gpt_6_astra="10")
    write(shared.sessions / "main.jsonl", session("main", shared.now - timedelta(hours=5)),
          served("a", shared.now - timedelta(minutes=200), shared.first, thread="main", tokens=1000))
    recorder = new_recorder(shared.url, shared.default)
    with monkeypatch.context() as patch:
        patch.setattr(recorder._pricer, "run", _nothing_priced)
        await recorder.run_once()
    assert await cells(shared) == {} and await charges(shared) == {"a": ("awaiting", None)}
    await recorder.run_once()
    assert await total(shared) == Cell(USD // 100, 1, 0)
    await recorder.stop()


async def _nothing_priced(*, deadline: float) -> int:
    return 0


async def charges(state) -> dict[str, tuple[str, int | None]]:
    db = await reopened(state)
    try:
        return {row[0]: tuple(row[1:]) for row in db.execute(
            "SELECT response_id, status, amount_pico_usd FROM codex_usage_charges")}
    finally:
        db.close()


async def test_a_tier_found_without_a_price_takes_the_amount_out_again(shared, clock, prices):
    """Priced at the assumed standard tier; its launch asked for one no catalog has a price for yet."""
    prices("no fast tier", tiers=("standard",), gpt_6_astra="10")
    thread, made_at = str(uuid4()), shared.now - timedelta(minutes=50)
    exec_run(shared, thread, "run", made_at)
    clock.now = made_at + timedelta(minutes=5)
    recorder = new_recorder(shared.url, shared.default)
    await recorder.run_once()
    assert await total(shared) == Cell(USD // 100, 1, 1)
    await launched_fast(shared, thread, made_at)
    recorder._pricer._launches_checked = None  # the next check is due
    await recorder.run_once()
    assert await total(shared) == Cell(None, 0, 0)
    clock.now = made_at + timedelta(minutes=10)
    prices("has it", gpt_6_astra="10")
    await recorder.run_once()
    assert await total(shared) == Cell(2 * USD // 100, 1, 0)
    await recorder.stop()


@pytest.mark.parametrize("change", ["first price", "another amount"])
async def test_a_failure_before_the_commit_leaves_charges_and_sums_as_they_were(
    shared, clock, prices, monkeypatch, change,
):
    """The amount and its sum are written in one transaction: neither is ever there without the other."""
    prices("only", gpt_6_astra="10")
    thread, made_at = str(uuid4()), shared.now - timedelta(minutes=50)
    exec_run(shared, thread, "run", made_at)
    clock.now = made_at + timedelta(minutes=5)
    recorder = new_recorder(shared.url, shared.default)
    if change == "another amount":
        await recorder.run_once()
        await launched_fast(shared, thread, made_at)
        recorder._pricer._launches_checked = None  # the next check is due
        before = {"run": ("provisional", USD // 100)}, Cell(USD // 100, 1, 1)
        after = {"run": ("priced", 2 * USD // 100)}, Cell(2 * USD // 100, 1, 0)
    else:
        before = {"run": ("awaiting", None)}, Cell(None, 0, 0)
        after = {"run": ("provisional", USD // 100)}, Cell(USD // 100, 1, 1)
    real = charge_store.add_up

    async def then_fails(session, buckets):
        await real(session, buckets)
        raise RuntimeError("the process is killed here")

    with monkeypatch.context() as patch:
        patch.setattr(charge_store, "add_up", then_fails)
        await recorder.run_once()
        assert recorder.last_result["pricing_error"] == "RuntimeError"
        assert (await charges(shared), await total(shared)) == before
    recorder._pricer._launches_checked = None
    await recorder.run_once()
    assert (await charges(shared), await total(shared)) == after
    await recorder.stop()


# ---------------------------------------------------------------- whose usage it is


async def test_a_record_that_lost_its_session_counts_for_the_thread_it_names(shared, clock, prices):
    """After a line nobody can read, a log's records name their thread and no session; the usage ledger counts them."""
    at = shared.now - timedelta(days=20)  # in another week: history is paid for like the rest
    prices("only", gpt_6_astra="10")
    write(shared.sessions / "main.jsonl", session("main", at), response("before", at, thread="main", tokens=1000),
          '{"type": "event_msg", "payload": \n',
          response("after", at, thread="main", tokens=3000, model_provider="openai"))
    recorder = new_recorder(shared.url, shared.default)
    await recorder.run_once()
    await recorder.stop()
    assert await cells(shared) == {
        ("main", bucket_of(at), "gpt-6-astra", "default"): Cell(4 * USD // 100, 2, 0)}


async def test_a_forks_replay_costs_nothing_more_whatever_its_log_still_says(shared, clock, prices):
    """Replayed with or without its session, before or after the thread's own log is read."""
    at = shared.now - timedelta(days=20)
    prices("only", gpt_6_astra="10")
    replayed = [response(name, at, thread="main", tokens=1000, model_provider="openai") for name in ("a", "b")]
    write(shared.sessions / "fork.jsonl", session("fork", at + timedelta(hours=1), parent_thread_id="main"),
          replayed[0], '{"type": "event_msg", "payload": \n', replayed[1],
          response("own", at + timedelta(hours=1), thread="fork", tokens=5000, model_provider="openai"))
    recorder = new_recorder(shared.url, shared.default)
    await recorder.run_once()
    only_the_fork = await cells(shared)
    write(shared.sessions / "main.jsonl", session("main", at), *replayed)
    await recorder.run_once()
    await recorder.stop()
    later = ("fork", bucket_of(at + timedelta(hours=1)), "gpt-6-astra", "default")
    earlier = ("main", bucket_of(at), "gpt-6-astra", "default")
    # "b" names only its thread, which is whose it is; "a" is told to be a copy, and waits for its own log.
    assert only_the_fork == {earlier: Cell(USD // 100, 1, 0), later: Cell(5 * USD // 100, 1, 0)}
    assert await cells(shared) == {earlier: Cell(2 * USD // 100, 2, 0), later: Cell(5 * USD // 100, 1, 0)}


# ---------------------------------------------------------------- databases of earlier versions


async def test_a_database_without_the_thread_and_the_sums_gets_both_at_the_next_start(shared, clock, prices):
    """As the build before this one leaves it: charges without a thread, and no table for their sums."""
    prices("only", gpt_6_astra="10")
    log = write(shared.sessions / "main.jsonl", session("main", shared.now - timedelta(hours=5)),
                served("a", shared.now - timedelta(minutes=200), shared.first, thread="main", tokens=1000))
    recorder = new_recorder(shared.url, shared.default)
    await recorder.run_once()
    await recorder.stop()
    await engine_pool.get_engine(shared.url).dispose()
    with sqlite3.connect(shared.path) as db:
        db.execute("DROP TABLE pricing_usage_buckets")
        db.execute("ALTER TABLE codex_usage_charges DROP COLUMN source_id")

    await new_database(shared.url)
    write(log, served("b", shared.now - timedelta(minutes=100), shared.first, thread="main", tokens=3000))
    recorder = new_recorder(shared.url, shared.default)
    await recorder.run_once()
    await recorder.stop()
    assert await charges(shared) == {"a": ("priced", USD // 100), "b": ("priced", 3 * USD // 100)}
    # What has no thread is in no cell, and so shown as without an amount, until the backfill names it.
    assert await total(shared) == Cell(3 * USD // 100, 1, 0)
