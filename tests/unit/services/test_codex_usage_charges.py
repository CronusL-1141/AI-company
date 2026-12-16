"""A request's price is settled once, at the catalog in use when it was made (task 203a103f).

From session log to account page: the production recorder reads and prices, the page
answers over HTTP, and every assertion on an amount reads it back from the database.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy.exc import OperationalError
from typer.testing import CliRunner

from aiteam.cli.app import app as cli
from aiteam.services import codex_usage_charges, codex_usage_pricer
from aiteam.services.codex_exec_launch_parser import wrapper_launch_metadata
from aiteam.services.codex_usage_charges import LAUNCH_WAIT
from aiteam.services.codex_usage_sources import source_namespace
from aiteam.services.pricing import load_catalog
from aiteam.storage.account_usage import AccountUsageRepository
from aiteam.storage.connection import get_session
from aiteam.storage.external_exec import ExternalExecRepository
from aiteam.storage.models import CodexExecLaunchModel
from aiteam.types import (
    CodexExecLaunchObservation,
    ExternalExecFinish,
    ExternalExecRegistration,
    PricingPlanAnchorReset,
)

from .._codex_plan import (
    WEEK_MS,
    account_key,
    line,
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
NEW_MODEL = "gpt-9-nova"  # a model only some of the catalogs here know
# A catalog an earlier version shipped, frozen here, and its digest as that version computed it.
SHIPPED_BEFORE = Path(__file__).parents[2] / "fixtures/pricing/openai_pricing_openai-2026-12-09.2.json"
SHIPPED_BEFORE_DIGEST = "80100151a8df0b6da6f7c8bbdedd7c4d4905e57c921b5db95daf5d2d6112a0ae"


@pytest_asyncio.fixture
async def shared(tmp_path):
    async with two_accounts_in_one_log_directory(tmp_path) as state:
        yield state


@pytest.fixture
def clock(shared, monkeypatch):
    """The pricer's clock, standing where a test puts it: it dates the catalogs and ends waits."""
    moving = SimpleNamespace(now=shared.now - timedelta(hours=4))
    monkeypatch.setattr(codex_usage_pricer, "utc_now", lambda: moving.now)
    return moving


@pytest.fixture
def prices(shared, monkeypatch):
    """Puts a catalog in use, as an upgrade or the automatic refresh does: a file with other content."""
    path = shared.tmp / "catalog.json"
    monkeypatch.setenv("AITEAM_PRICING_CATALOG", str(path))

    def use(version: str, *, tiers: tuple[str, ...] = ("standard", "fast"), **input_rates: str) -> None:
        """Standard dollars per million input tokens, by model with ``_`` for ``-``; ``fast`` is twice that."""
        catalog = load_packaged()
        (shape,) = [item for item in catalog["records"] if (item["model"], item["tier"], item["min_input_tokens"]) == (
            "gpt-6-astra", "standard", 0)]
        catalog.update(version=version, unpriced_models=[], aliases={}, speed_modes=[], records=[
            {**shape, "model": model.replace("_", "-"), "tier": tier,
             "rates": {**shape["rates"], "input": str(Decimal(rate) * times)}}
            for model, rate in input_rates.items() for tier, times in (("standard", 1), ("fast", 2)) if tier in tiers])
        path.write_text(json.dumps(catalog), encoding="utf-8")

    use.path = path
    return use


def load_packaged() -> dict:
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("AITEAM_PRICING_CATALOG", raising=False)
        return load_catalog().model_dump(mode="json")


def stored(state) -> dict[str, tuple]:
    """Every charge as it is in the database."""
    with sqlite3.connect(state.path) as db:
        return {row[0]: row[1:] for row in db.execute("SELECT * FROM codex_usage_charges ORDER BY response_id")}


def amounts(state) -> dict[str, Decimal | None]:
    with sqlite3.connect(state.path) as db:
        return {key: None if amount is None else Decimal(amount) / 10**12 for key, amount in db.execute(
            "SELECT response_id, amount_pico_usd FROM codex_usage_charges ORDER BY response_id")}


async def shown(state, recorder, key: str = FIRST, *, resets_at: datetime | None = None, percent: int = 50) -> dict:
    """A new sample, and what the account page then shows."""
    await observe(state.url, key, percent, resets_at or state.first)
    (estimate,) = await page(state.url, recorder, key)
    return estimate


def catalogs_of(estimate: dict) -> list[tuple[str, int]]:
    return [(item["version"], item["request_count"]) for item in estimate["price_catalogs"]]


# ---------------------------------------------------------------- one price, kept


async def test_a_price_change_within_the_window_applies_to_later_requests_only(shared, clock, prices):
    ago = lambda minutes: shared.now - timedelta(minutes=minutes)  # noqa: E731
    prices("before", gpt_6_astra="10")
    log = write(shared.sessions / "main.jsonl", session("main", ago(300)),
                served("a", ago(290), shared.first, thread="main", tokens=1000))
    recorder = new_recorder(shared.url, shared.default)
    first = await shown(shared, recorder)
    assert Decimal(first["delta_usd"]) == Decimal("0.01") and catalogs_of(first) == [("before", 1)]
    before = stored(shared)

    clock.now = ago(120)
    prices("cheaper", gpt_6_astra="4")
    # "late" was made before the change and is written after it; "b" was made after it.
    write(log, served("late", ago(130), shared.first, thread="main", tokens=2000),
          served("b", ago(110), shared.first, thread="main", tokens=5000))
    estimate = await shown(shared, recorder)
    assert amounts(shared) == {"a": Decimal("0.01"), "late": Decimal("0.02"), "b": Decimal("0.02")}
    assert Decimal(estimate["delta_usd"]) == Decimal("0.05")
    assert Decimal(estimate["estimated_total_usd"]) == Decimal("0.1")
    assert catalogs_of(estimate) == [("before", 2), ("cheaper", 1)]
    assert datetime.fromisoformat(estimate["price_catalogs"][1]["in_use_from"]) == ago(120)
    assert stored(shared)["a"] == before["a"]
    await recorder.stop()


async def test_a_request_without_a_price_is_settled_by_the_first_catalog_that_has_one(shared, clock, prices):
    ago = lambda minutes: shared.now - timedelta(minutes=minutes)  # noqa: E731
    prices("lacks it", gpt_6_astra="10")
    write(shared.sessions / "main.jsonl", session("main", ago(200)),
          served("new", ago(190), shared.first, thread="main", tokens=1000, model=NEW_MODEL))
    recorder = new_recorder(shared.url, shared.default)
    estimate = await shown(shared, recorder)
    assert (estimate["status"], estimate["reason_code"], estimate["unpriced_models"]) == (
        "unavailable", "pricing_incomplete", [NEW_MODEL])

    for minutes, version, rate, expected in (
        (150, "still lacks it", None, None), (100, "has it", "7", "0.007"), (50, "changed it", "3", "0.007"),
        (20, "dropped it", None, "0.007"),
    ):
        clock.now = ago(minutes)
        prices(version, gpt_6_astra="10", **({} if rate is None else {NEW_MODEL: rate}))
        await recorder.run_once()
        assert amounts(shared) == {"new": None if expected is None else Decimal(expected)}, version
    estimate = await shown(shared, recorder)
    assert (estimate["status"], estimate["unpriced_models"]) == ("estimated", [])
    assert Decimal(estimate["delta_usd"]) == Decimal("0.007") and catalogs_of(estimate) == [("has it", 1)]
    await recorder.stop()


async def test_a_catalog_that_returns_is_in_use_again_from_then_on(shared, clock, prices):
    """An upgrade taken back, or a refreshed file removed: the same content, from another moment."""
    ago = lambda minutes: shared.now - timedelta(minutes=minutes)  # noqa: E731
    log = write(shared.sessions / "main.jsonl", session("main", ago(250)))
    recorder = new_recorder(shared.url, shared.default)
    for minutes, version, rate in ((200, "one", "10"), (150, "two", "4"), (100, "one", "10")):
        clock.now = ago(minutes)
        prices(version, gpt_6_astra=rate)
        await recorder.run_once()
    write(log, *(served(f"at-{minutes}", ago(minutes), shared.first, thread="main")
                 for minutes in (240, 190, 140, 90)))  # the first from before any catalog was noted
    estimate = await shown(shared, recorder)
    assert amounts(shared) == {"at-240": Decimal("0.01"), "at-190": Decimal("0.01"), "at-140": Decimal("0.004"),
                               "at-90": Decimal("0.01")}
    assert catalogs_of(estimate) == [("one", 2), ("two", 1), ("one", 1)]
    await recorder.stop()


async def test_an_upgrade_prices_what_was_used_while_the_service_was_down_at_the_catalog_before_it(
    shared, clock, prices,
):
    ago = lambda minutes: shared.now - timedelta(minutes=minutes)  # noqa: E731
    prices("old version", gpt_6_astra="10")
    log = write(shared.sessions / "main.jsonl", session("main", ago(200)))
    recorder = new_recorder(shared.url, shared.default)
    await recorder.run_once()
    await recorder.stop()
    write(log, served("meanwhile", ago(60), shared.first, thread="main"))
    prices("new version", gpt_6_astra="4")
    clock.now = ago(30)
    recorder = new_recorder(shared.url, shared.default)
    write(log, served("after", ago(20), shared.first, thread="main"))
    estimate = await shown(shared, recorder)
    assert amounts(shared) == {"after": Decimal("0.004"), "meanwhile": Decimal("0.01")}
    assert catalogs_of(estimate) == [("old version", 1), ("new version", 1)]
    await recorder.stop()


async def test_a_catalog_stored_by_an_earlier_version_still_prices_its_time(shared, clock, prices):
    """Stored catalogs are kept for good: one written before today's models must read back as it was."""
    ago = lambda minutes: shared.now - timedelta(minutes=minutes)  # noqa: E731
    content = SHIPPED_BEFORE.read_text(encoding="utf-8")
    with sqlite3.connect(shared.path) as db:
        db.execute("INSERT INTO pricing_catalog_periods (in_use_from, version, catalog_sha256, origin, payload) "
                   "VALUES (?, 'openai-2026-12-09.2', ?, 'bundled', ?)",
                   (f"{ago(200):%Y-%m-%d %H:%M:%S.%f}", SHIPPED_BEFORE_DIGEST, content))
    prices.path.write_text(content, encoding="utf-8")
    recorder = new_recorder(shared.url, shared.default)
    await recorder.run_once()
    with sqlite3.connect(shared.path) as db:  # the same file is the same catalog: not in use anew
        assert db.execute("SELECT COUNT(*) FROM pricing_catalog_periods").fetchone() == (1,)
    clock.now = ago(100)
    prices("today", gpt_6_astra="4")
    write(shared.sessions / "main.jsonl", session("main", ago(190)),
          served("then", ago(180), shared.first, thread="main"), served("now", ago(90), shared.first, thread="main"))
    estimate = await shown(shared, recorder)
    assert amounts(shared) == {"then": Decimal("0.01"), "now": Decimal("0.004")}
    assert catalogs_of(estimate) == [("openai-2026-12-09.2", 1), ("today", 1)]
    await recorder.stop()


async def test_restarts_other_homes_and_rewritten_logs_neither_reprice_nor_repeat(shared, clock, prices):
    ago = lambda minutes: shared.now - timedelta(minutes=minutes)  # noqa: E731
    prices("first", gpt_6_astra="10")
    lines = [served(name, ago(minutes), shared.first, thread="main", tokens=tokens)
             for name, minutes, tokens in (("a", 190, 1000), ("b", 180, 2000))]
    log = write(shared.sessions / "main.jsonl", session("main", ago(200)), *lines)
    recorder = new_recorder(shared.url, shared.default)
    estimate = await shown(shared, recorder)
    before = stored(shared)
    await recorder.stop()

    clock.now = ago(100)
    prices("other", gpt_6_astra="99")
    log.write_text(session("main", ago(200), cwd="/rewritten") + "".join(lines))  # read from the start again
    write(shared.default / "archived_sessions" / "copy.jsonl", session("main", ago(200), cwd="/copy"), *lines)
    # A fork repeats its parent's records in a log of its own, under its own window.
    write(shared.sessions / "fork.jsonl", session("fork", ago(90), parent_thread_id="main"),
          response("a", ago(190), thread="main"), response("b", ago(180), thread="main", tokens=2000),
          quota(ago(89), shared.second))
    for home in (*shared.homes, shared.default):
        recorder = new_recorder(shared.url, home)
        again = await shown(shared, recorder)
        assert stored(shared) == before and again["delta_usd"] == estimate["delta_usd"], home
        assert again["unattributed_request_count"] == 0
        await recorder.stop()


async def test_a_copy_recorded_before_the_response_itself_does_not_price_it_twice(shared, clock, prices):
    ago = lambda minutes: shared.now - timedelta(minutes=minutes)  # noqa: E731
    prices("only", gpt_6_astra="10")
    write(shared.sessions / "fork.jsonl", session("fork", ago(90), parent_thread_id="main"),
          response("a", ago(190), thread="main", tokens=9999))
    recorder = new_recorder(shared.url, shared.default)
    estimate = await shown(shared, recorder)
    assert stored(shared) == {} and estimate["status"] == "unavailable"  # the copy alone is nobody's usage
    write(shared.sessions / "main.jsonl", session("main", ago(200)),
          served("a", ago(190), shared.first, thread="main", tokens=1000))
    estimate = await shown(shared, recorder)
    assert amounts(shared) == {"a": Decimal("0.01")} and estimate["priced_request_count"] == 1
    await recorder.stop()


async def test_the_page_and_new_samples_price_nothing_and_new_requests_are_priced_alone(
    shared, clock, prices, monkeypatch,
):
    """The page stays open and is read again and again while a session writes and samples come in."""
    ago = lambda minutes: shared.now - timedelta(minutes=minutes)  # noqa: E731
    prices("only", gpt_6_astra="10")
    quoted = []
    real = codex_usage_charges.quote_requests

    def counted(request, catalog):
        quoted.extend(item.request_id for item in request.requests)
        return real(request, catalog)

    monkeypatch.setattr(codex_usage_charges, "quote_requests", counted)
    log = write(shared.sessions / "main.jsonl", session("main", ago(200)))
    recorder = new_recorder(shared.url, shared.default)
    written = []
    for turn in range(6):
        names = [f"r{turn}-{number}" for number in range(5)]
        write(log, *(served(name, ago(190 - 10 * turn), shared.first, thread="main") for name in names))
        written += names
        for percent in (20 + turn, 21 + turn):
            estimate = await shown(shared, recorder, percent=percent)
            (again,) = await page(shared.url, recorder, FIRST)
            assert again["priced_request_count"] == estimate["priced_request_count"] == len(written)
        assert sorted(quoted) == sorted(written), f"turn {turn}"  # each of them exactly once
    await recorder.stop()
    restarted = new_recorder(shared.url, shared.default)
    await shown(shared, restarted)
    assert len(quoted) == len(written)
    await restarted.stop()


# ---------------------------------------------------------------- what a request costs


def tokens(total: int, *, cached: int = 0, written: int = 0, output: int = 0) -> dict:
    return {"input_tokens": total, "cached_input_tokens": cached, "cache_write_input_tokens": written,
            "output_tokens": output, "reasoning_output_tokens": 0, "total_tokens": total + output}


async def test_each_request_is_charged_by_its_own_kinds_of_tokens_tier_and_length(shared, monkeypatch):
    monkeypatch.delenv("AITEAM_PRICING_CATALOG", raising=False)  # the packaged rates
    ago = lambda minutes: shared.now - timedelta(minutes=minutes)  # noqa: E731
    mixed = tokens(1000, cached=600, written=100, output=50)
    write(shared.sessions / "main.jsonl", session("main", ago(200)),
          served("mixed", ago(190), shared.first, thread="main", usage=mixed),
          served("fast", ago(180), shared.first, thread="main", usage=mixed, tier="fast"),
          served("long", ago(170), shared.first, thread="main", usage=tokens(300_000, cached=290_000, output=1000)),
          served("impossible", ago(160), shared.first, thread="main", usage=tokens(10, cached=20)))
    recorder = new_recorder(shared.url, shared.default)
    estimate = await shown(shared, recorder)
    assert amounts(shared) == {
        "mixed": Decimal("0.00735"),  # 300 x $10 + 600 x $1 + 100 x $12.5 + 50 x $50, per million
        "fast": Decimal("0.0147"),  # twice that
        "long": Decimal("0.855"),  # over 272,000 tokens of input, all of it at the long rates
        "impossible": None,  # more cached than sent: nothing to charge by
    }
    assert Decimal(estimate["delta_usd"]) == Decimal("0.87705")
    assert (estimate["priced_request_count"], estimate["unpriced_request_count"]) == (3, 1)
    assert (estimate["pricing_mode"], estimate["assumed_tier_request_count"]) == ("logged_tier", 0)
    (signal,) = estimate["price_verification"]
    assert (signal["model"], signal["canonical_model"], signal["verification"]) == (
        "gpt-6-astra", "gpt-6-astra", "manual")
    await recorder.stop()


async def test_a_tier_or_a_length_without_a_price_waits_for_one_and_is_never_priced_as_another(
    shared, clock, prices,
):
    ago = lambda minutes: shared.now - timedelta(minutes=minutes)  # noqa: E731
    full = load_packaged()
    short = {**full, "version": "short and standard only", "records": [
        item for item in full["records"] if (item["tier"], item["min_input_tokens"]) == ("standard", 0)]}
    prices.path.write_text(json.dumps(short), encoding="utf-8")
    write(shared.sessions / "main.jsonl", session("main", ago(200)),
          served("plain", ago(190), shared.first, thread="main"),
          served("fast", ago(180), shared.first, thread="main", tier="fast"),
          served("long", ago(170), shared.first, thread="main", tokens=300_000))
    recorder = new_recorder(shared.url, shared.default)
    estimate = await shown(shared, recorder)
    assert amounts(shared) == {"plain": Decimal("0.01"), "fast": None, "long": None}
    assert (estimate["status"], estimate["unpriced_models"], estimate["unpriced_request_count"]) == (
        "estimated", ["gpt-6-astra"], 2)
    clock.now = ago(100)
    prices.path.write_text(json.dumps(full), encoding="utf-8")
    await recorder.run_once()
    assert amounts(shared) == {"plain": Decimal("0.01"), "fast": Decimal("0.02"), "long": Decimal("6")}
    await recorder.stop()


async def test_whose_usage_a_record_is_decides_whether_it_is_charged(shared, clock, prices):
    """Not where it was found: what states no window of the account is counted apart or left out."""
    ago = lambda minutes: shared.now - timedelta(minutes=minutes)  # noqa: E731
    prices("only", gpt_6_astra="10")
    # A Codex version that wrote counts only; the same through a gateway of its own.
    write(shared.sessions / "counts.jsonl", session("counts", ago(200)),
          quota(ago(190), shared.first, tokens=1000), quota(ago(189), shared.first, tokens=2000))
    write(shared.sessions / "gateway.jsonl", session("gateway", ago(180), provider="some-gateway"),
          quota(ago(170), None, tokens=1000))
    # The plan reached under another provider name: its replies state the plan's window.
    write(shared.sessions / "alias.jsonl", session("alias", ago(160), provider="my-openai"),
          served("through-alias", ago(150), shared.first, thread="alias", tokens=3000))
    # A child's record that does not say which thread made the request may be its parent's history.
    write(shared.sessions / "child.jsonl", session("child", ago(140), parent_thread_id="unseen"),
          response("unsure", ago(130), thread=None, tokens=50_000))
    recorder = new_recorder(shared.url, shared.default)
    estimate = await shown(shared, recorder)
    assert amounts(shared) == {"through-alias": Decimal("0.03")}
    assert Decimal(estimate["delta_usd"]) == Decimal("0.03")
    assert estimate["unattributed_request_count"] == 2
    await recorder.stop()


async def test_usage_made_at_the_chosen_start_is_before_it_and_at_the_sample_within_it(shared, clock, prices):
    ago = lambda minutes: shared.now - timedelta(minutes=minutes)  # noqa: E731
    prices("only", gpt_6_astra="10")
    write(shared.sessions / "main.jsonl", session("main", ago(200)),
          served("at-start", ago(100), shared.first, thread="main", tokens=1000),
          served("at-sample", ago(50), shared.first, thread="main", tokens=2000),
          served("after-sample", ago(49), shared.first, thread="main", tokens=4000))
    await observe(shared.url, FIRST, 10, shared.first, at=ago(100))
    await AccountUsageRepository(shared.url).reset_plan_anchor(
        FIRST, PricingPlanAnchorReset(limit_id="codex", window_duration_ms=WEEK_MS))
    await observe(shared.url, FIRST, 20, shared.first, at=ago(50))
    recorder = new_recorder(shared.url, shared.default)
    (estimate,) = await page(shared.url, recorder, FIRST)
    assert Decimal(estimate["delta_usd"]) == Decimal("0.02")
    await recorder.stop()


# ---------------------------------------------------------------- recorded is not priced


async def test_requests_recorded_but_not_priced_yet_give_no_amount(shared, clock, prices, monkeypatch):
    ago = lambda minutes: shared.now - timedelta(minutes=minutes)  # noqa: E731
    prices("only", gpt_6_astra="10")
    write(shared.sessions / "main.jsonl", session("main", ago(200)),
          *(served(f"r{number}", ago(190 - number), shared.first, thread="main") for number in range(5)),
          served("another-accounts", ago(100), shared.second, thread="main"))
    await observe(shared.url, SECOND, 10, shared.second)
    recorder = new_recorder(shared.url, shared.default)
    # Pricing fails as a whole; then each tick has time for two requests only.
    with monkeypatch.context() as patch:
        patch.setattr(recorder._pricer._charges, "save", _locked)
        estimate = await shown(shared, recorder)
        assert recorder.last_result["pricing_error"] == "OperationalError"
        assert (estimate["pending_request_count"], estimate["pending_file_count"]) == (5, None)
    monkeypatch.setattr(codex_usage_pricer, "_BATCH", 2)
    monkeypatch.setattr(codex_usage_pricer, "time", SimpleNamespace(monotonic=lambda: float("inf")))
    pending = []
    while estimate["status"] != "estimated":
        assert (estimate["status"], estimate["reason_code"]) == ("unavailable", "local_usage_incomplete")
        assert estimate["estimated_total_usd"] is None and estimate["delta_usd"] is None
        pending.append(estimate["pending_request_count"])
        assert len(pending) < 10, pending
        await recorder.run_once()
        (estimate,) = await page(shared.url, recorder, FIRST)
    assert pending == sorted(pending, reverse=True) and pending[0] == 5 and len(pending) >= 3
    assert estimate["pending_request_count"] is None
    assert Decimal(estimate["delta_usd"]) == Decimal("0.05")
    await recorder.stop()


async def _locked(charges):
    raise OperationalError("UPDATE", {}, Exception("database is locked"))


async def test_requests_waiting_for_a_catalog_that_just_came_give_no_amount_until_it_was_tried(
    shared, clock, prices, monkeypatch,
):
    """No price at any catalog so far is an answer; not tried at the newest one yet is not."""
    ago = lambda minutes: shared.now - timedelta(minutes=minutes)  # noqa: E731
    prices("lacks it", gpt_6_astra="10")
    write(shared.sessions / "main.jsonl", session("main", ago(200)),
          served("known", ago(190), shared.first, thread="main"),
          *(served(f"new-{number}", ago(180 - number), shared.first, thread="main", model=NEW_MODEL)
            for number in range(5)))
    recorder = new_recorder(shared.url, shared.default)
    estimate = await shown(shared, recorder)
    assert (estimate["status"], estimate["pending_request_count"], estimate["unpriced_models"]) == (
        "estimated", None, [NEW_MODEL])

    monkeypatch.setattr(codex_usage_pricer, "_BATCH", 2)
    monkeypatch.setattr(codex_usage_pricer, "time", SimpleNamespace(monotonic=lambda: float("inf")))
    for minutes, version, rates, total in (
        (100, "still lacks it", {}, "0.01"), (50, "has it", {NEW_MODEL: "7"}, "0.045"),
    ):
        clock.now = ago(minutes)
        prices(version, gpt_6_astra="10", **rates)
        pending = []
        for _ in range(3):  # each tick has time for two of the five
            await recorder.run_once()
            (estimate,) = await page(shared.url, recorder, FIRST)
            pending.append(estimate["pending_request_count"])
            assert (estimate["status"], estimate["delta_usd"]) == (
                ("estimated", total) if pending[-1] is None else ("unavailable", None)), (version, pending)
        assert pending == [3, 1, None], version
        assert estimate["unpriced_models"] == ([] if rates else [NEW_MODEL])
    await recorder.stop()


async def test_an_unreadable_catalog_leaves_amounts_alone_and_the_last_one_in_use(shared, clock, prices, caplog):
    ago = lambda minutes: shared.now - timedelta(minutes=minutes)  # noqa: E731
    log = write(shared.sessions / "main.jsonl", session("main", ago(200)),
                served("a", ago(190), shared.first, thread="main"))
    prices.path.write_text("{", encoding="utf-8")
    recorder = new_recorder(shared.url, shared.default)
    estimate = await shown(shared, recorder)  # none was ever readable: nothing can be priced
    assert (estimate["status"], estimate["reason_code"]) == ("unavailable", "pricing_unavailable")

    prices("readable", gpt_6_astra="10")
    await recorder.run_once()
    prices.path.write_text("{", encoding="utf-8")
    write(log, served("b", ago(100), shared.first, thread="main"))
    caplog.clear()
    for _ in range(3):
        await recorder.run_once()
    estimate = await shown(shared, recorder)
    assert Decimal(estimate["delta_usd"]) == Decimal("0.02") and catalogs_of(estimate) == [("readable", 2)]
    assert [record.name for record in caplog.records].count(codex_usage_pricer.__name__) == 1  # said once
    await recorder.stop()


# ---------------------------------------------------------------- tiers a launch asked for


def exec_run(state, thread: str, response_id: str, at: datetime) -> None:
    """A ``codex exec`` session of one response, whose log states no tier."""
    write(state.sessions / f"{thread}.jsonl", session(thread, at - timedelta(minutes=5), source="exec"),
          line("turn_context", at - timedelta(minutes=4), {"turn_id": "turn-one", "model": "gpt-6-astra"}),
          response(response_id, at, thread=thread, tier=None, turn_id="turn-one"),
          quota(at + timedelta(seconds=1), state.first))


async def launched_fast(state, thread: str, at: datetime) -> None:
    """The launch of that run at the fast tier, registered by its wrapper."""
    launches = ExternalExecRepository(state.url)
    await launches.init_db()
    launch = ExternalExecRegistration(
        invocation_id=str(uuid4()), source_namespace=source_namespace(state.default),
        started_at=at - timedelta(minutes=6), **wrapper_launch_metadata(["-c", "service_tier=fast", "p"]))
    await launches.register(launch)
    await launches.bind_thread(launch.invocation_id, thread)
    await launches.finish(launch.invocation_id, ExternalExecFinish(
        status="completed", exit_code=0, finished_at=at + timedelta(minutes=1)))


async def test_a_launch_registered_late_corrects_the_tier_once_and_a_day_settles_the_rest(shared, clock, prices):
    """``codex exec`` is bound to its session when it ends; its log may state no tier."""
    ago = lambda minutes: shared.now - timedelta(minutes=minutes)  # noqa: E731
    prices("only", gpt_6_astra="10")
    asked, unknown = str(uuid4()), str(uuid4())
    for thread, name in ((asked, "asked"), (unknown, "unknown")):
        exec_run(shared, thread, name, ago(50))
    clock.now = ago(45)
    recorder = new_recorder(shared.url, shared.default)
    estimate = await shown(shared, recorder)
    assert Decimal(estimate["delta_usd"]) == Decimal("0.02") and estimate["assumed_tier_request_count"] == 2

    await launched_fast(shared, asked, ago(50))
    recorder._pricer._launches_checked = None  # the next check is due
    await recorder.run_once()
    assert amounts(shared) == {"asked": Decimal("0.02"), "unknown": Decimal("0.01")}
    estimate = await shown(shared, recorder)
    assert (estimate["requested_tier_request_count"], estimate["assumed_tier_request_count"]) == (1, 1)
    assert estimate["pricing_mode"] == "launch_requested"
    assert _statuses(shared) == {"asked": "priced", "unknown": "provisional"}

    clock.now = ago(50) + LAUNCH_WAIT
    recorder._pricer._launches_checked = None
    await recorder.run_once()
    assert _statuses(shared) == {"asked": "priced", "unknown": "priced"}
    assert amounts(shared) == {"asked": Decimal("0.02"), "unknown": Decimal("0.01")}
    await recorder.stop()


async def test_runs_first_read_days_later_are_priced_at_the_tier_their_launch_asked_for(shared, clock, prices):
    """An upgrade, or a service that was down for a while: the launch is known before the log is read."""
    ago = lambda hours: shared.now - timedelta(hours=hours)  # noqa: E731
    prices("only", gpt_6_astra="10")
    clock.now = shared.now
    threads = {name: str(uuid4()) for name in ("two-days-ago", "yesterday", "no-launch", "recent")}
    for name, hours in (("two-days-ago", 47), ("yesterday", 30), ("no-launch", 29), ("recent", 1)):
        exec_run(shared, threads[name], name, ago(hours))
    await launched_fast(shared, threads["two-days-ago"], ago(47))
    await launched_fast(shared, threads["yesterday"], ago(30))
    recorder = new_recorder(shared.url, shared.default)
    estimate = await shown(shared, recorder)
    assert amounts(shared) == {"two-days-ago": Decimal("0.02"), "yesterday": Decimal("0.02"),
                               "no-launch": Decimal("0.01"), "recent": Decimal("0.01")}
    # Looked up, only the one a launch may still be registered for stays open.
    assert _statuses(shared) == {"two-days-ago": "priced", "yesterday": "priced", "no-launch": "priced",
                                 "recent": "provisional"}
    assert Decimal(estimate["delta_usd"]) == Decimal("0.06")
    assert (estimate["requested_tier_request_count"], estimate["assumed_tier_request_count"]) == (2, 2)
    await recorder.stop()


@pytest.mark.parametrize("failure", ["raises", "unreadable-store"])
async def test_a_failed_launch_lookup_makes_nothing_final(shared, clock, prices, monkeypatch, failure):
    """A store that cannot be read is not a store without a launch."""
    ago = lambda hours: shared.now - timedelta(hours=hours)  # noqa: E731
    prices("only", gpt_6_astra="10")
    clock.now = shared.now
    thread = str(uuid4())
    exec_run(shared, thread, "run", ago(30))
    await launched_fast(shared, thread, ago(30))
    recorder = new_recorder(shared.url, shared.default)
    store = shared.default / "data" / "ai-team-os" / "external-exec.db"

    async def unavailable(*args, **kwargs):
        raise RuntimeError("synthetic")

    with monkeypatch.context() as patch:
        if failure == "raises":
            patch.setattr(codex_usage_pricer.codex_exec_launch, "load_launch_tier_evidence", unavailable)
        else:
            write(store, "not a database, and long enough to be told so" * 20)
        estimate = await shown(shared, recorder)
    assert "pricing_error" not in recorder.last_result
    assert (estimate["status"], Decimal(estimate["delta_usd"])) == ("estimated", Decimal("0.01"))
    assert _statuses(shared) == {"run": "provisional"}

    store.unlink(missing_ok=True)
    recorder._pricer._launches_checked = None  # the next check is due
    await recorder.run_once()
    assert (amounts(shared), _statuses(shared)) == ({"run": Decimal("0.02")}, {"run": "priced"})
    await recorder.stop()


async def test_launches_whose_end_was_never_seen_do_not_crowd_out_a_recent_one(shared, clock, prices):
    """A background run is registered without an end: such launches only ever add up."""
    ago = lambda hours: shared.now - timedelta(hours=hours)  # noqa: E731
    prices("only", gpt_6_astra="10")
    clock.now = shared.now
    open_ended = [CodexExecLaunchObservation(
        launch_id=f"{number:064x}", caller_session_id="caller", tool_use_id=f"call-{number}", exec_mode="new",
        requested_service_tier="fast", requested_metadata_source="cc_bash_command", state="bound",
        binding_reason="bound", pre_seen=True, background=True, source_namespace=source_namespace(shared.default),
        thread_id=str(uuid4()), started_at=ago(48)) for number in range(1001)]
    async with get_session(shared.url) as db:
        db.add_all(CodexExecLaunchModel(
            launch_id=launch.launch_id, thread_id=launch.thread_id, started_at=launch.started_at, state=launch.state,
            payload=launch.model_dump(mode="json")) for launch in open_ended)
    thread = str(uuid4())
    exec_run(shared, thread, "run", ago(1))
    await launched_fast(shared, thread, ago(1))
    recorder = new_recorder(shared.url, shared.default)
    estimate = await shown(shared, recorder)
    assert (Decimal(estimate["delta_usd"]), estimate["requested_tier_request_count"]) == (Decimal("0.02"), 1)
    assert (amounts(shared), _statuses(shared)) == ({"run": Decimal("0.02")}, {"run": "priced"})
    await recorder.stop()


def index_of_other_threads(home: Path) -> None:
    """The home's own list of threads, recently in use and without any of the sessions here."""
    with sqlite3.connect(home / "state_5.sqlite") as db:
        db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
        db.execute("CREATE INDEX idx_threads_updated_at ON threads(updated_at, id)")
        db.execute("INSERT INTO threads VALUES (?, NULL, ?)", (str(uuid4()), 2**31))


async def test_a_launch_counts_for_a_session_the_home_does_not_list(shared, clock, prices):
    """Homes share their logs, and each lists only the threads it ran itself."""
    at = shared.now - timedelta(hours=1)
    prices("only", gpt_6_astra="10")
    clock.now = shared.now
    thread = str(uuid4())
    exec_run(shared, thread, "run", at)
    await launched_fast(shared, thread, at)
    index_of_other_threads(shared.default)
    recorder = new_recorder(shared.url, shared.default)
    estimate = await shown(shared, recorder)
    assert (Decimal(estimate["delta_usd"]), estimate["requested_tier_request_count"]) == (Decimal("0.02"), 1)
    await recorder.stop()


@pytest.mark.parametrize("tiers", [("standard", "fast"), ("fast",)], ids=["both-tiers", "fast-only"])
async def test_a_tier_a_launch_asked_for_is_kept_until_it_has_a_price(shared, clock, prices, tiers):
    """The launch is known while no catalog has the model; the price comes days later, to another home."""
    ago = lambda hours: shared.now - timedelta(hours=hours)  # noqa: E731
    prices("lacks it", gpt_9_nova="10")
    clock.now = ago(46)
    thread = str(uuid4())
    exec_run(shared, thread, "run", ago(47))
    await launched_fast(shared, thread, ago(47))
    recorder = new_recorder(shared.url, shared.default)
    estimate = await shown(shared, recorder)
    assert (estimate["reason_code"], estimate["unpriced_models"]) == ("pricing_incomplete", ["gpt-6-astra"])
    await recorder.stop()
    with sqlite3.connect(shared.path) as db:  # kept with the response: no later lookup is needed for it
        assert db.execute("SELECT status, service_tier, tier_basis FROM codex_usage_charges").fetchall() == [
            ("unpriced", "fast", "requested")]

    clock.now = ago(1)
    prices("has it", tiers=tiers, gpt_6_astra="10")
    _, other_home, _ = shared.homes
    index_of_other_threads(other_home)
    recorder = new_recorder(shared.url, other_home)
    estimate = await shown(shared, recorder)
    assert (Decimal(estimate["delta_usd"]), estimate["requested_tier_request_count"]) == (Decimal("0.02"), 1)
    assert (amounts(shared), _statuses(shared)) == ({"run": Decimal("0.02")}, {"run": "priced"})
    await recorder.stop()


def _statuses(state) -> dict[str, str]:
    with sqlite3.connect(state.path) as db:
        return dict(db.execute("SELECT response_id, status FROM codex_usage_charges"))


# ---------------------------------------------------------------- history and the check by hand


async def test_history_no_window_can_hold_any_more_is_recorded_without_being_priced(shared, clock, prices):
    prices("only", gpt_6_astra="10")
    long_ago = shared.now - timedelta(days=40)
    write(shared.sessions / "old.jsonl", session("old", long_ago),
          served("ended", long_ago, long_ago + timedelta(days=3), thread="old"),
          served("recent", shared.now - timedelta(hours=1), shared.first, thread="old"))
    recorder = new_recorder(shared.url, shared.default)
    await shown(shared, recorder)
    assert amounts(shared) == {"recent": Decimal("0.01")}
    with sqlite3.connect(shared.path) as db:
        assert db.execute("SELECT COUNT(*) FROM codex_usage_observations WHERE kind = 'ledger'").fetchone() == (2,)
    await recorder.stop()


async def test_the_check_recomputes_a_window_and_says_where_it_parts_from_the_stored_amounts(shared, clock, prices):
    ago = lambda minutes: shared.now - timedelta(minutes=minutes)  # noqa: E731
    prices("before", gpt_6_astra="10")
    log = write(shared.sessions / "main.jsonl", session("main", ago(200)),
                served("a", ago(190), shared.first, thread="main", tokens=1000))
    recorder = new_recorder(shared.url, shared.default)
    await recorder.run_once()
    clock.now = ago(100)
    prices("after", gpt_6_astra="4")
    write(log, served("b", ago(90), shared.first, thread="main", tokens=1000),
          served("unknown-model", ago(80), shared.first, thread="main", model=NEW_MODEL),
          served("another-accounts", ago(70), shared.second, thread="main", tokens=50_000))
    await observe(shared.url, SECOND, 0, shared.second)
    await shown(shared, recorder)
    await recorder.stop()

    async def run():  # as a process of its own would: no event loop running where the command starts
        return await asyncio.to_thread(
            CliRunner().invoke, cli, ["account-usage", "check", "--db", str(shared.path)])

    agreed = await run()
    assert agreed.exit_code == 0, agreed.output
    assert "存下 $0.0140，重算 $0.0140，相差 $0.0000" in agreed.output
    before = stored(shared)
    with sqlite3.connect(shared.path) as db:
        db.execute("UPDATE codex_usage_charges SET amount_pico_usd = 5000000000 WHERE response_id = 'b'")
        db.execute("DELETE FROM codex_usage_charges WHERE response_id = 'a'")
    parted = await run()
    assert parted.exit_code == 2, parted.output
    assert "存下 $0.0050，重算 $0.0040，相差 $0.0010" in parted.output
    assert "不一致 b：存下 $0.005000，重算 $0.004000" in parted.output
    assert "有记录、没有入账 1 次" in parted.output
    after = stored(shared)
    assert set(after) == {"b", "unknown-model", "another-accounts"} and after["b"] != before["b"]  # it changes nothing


def test_the_check_refuses_a_database_that_is_not_there(tmp_path):
    missing = CliRunner().invoke(cli, ["account-usage", "check", "--db", str(tmp_path / "none.db")])
    assert missing.exit_code == 1 and not (tmp_path / "none.db").exists()

