"""Choosing the catalog in use, refreshing it from LiteLLM's table, and when a refresh runs.

Every test has its own data directory; the table comes from a saved slice of the real one.
"""

import asyncio
import gzip
import itertools
import json
import logging
import time
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import get_args

import httpx
import pytest
from pydantic import ValidationError

from aiteam import atomic_write, one_shot_child
from aiteam.one_shot_child import OneShotChildError
from aiteam.services import claude_pricing, claude_tariff, pricing_refresh
from aiteam.services.pricing import (
    bundled_catalog,
    catalog_in_use,
    catalog_text,
    choose_catalog,
    content_key,
    load_catalog,
    rate_verification,
)
from aiteam.services.pricing_litellm import decode_table
from aiteam.types import CatalogRefreshError, PricingAutoUpdate, PricingCatalogChoice, PricingRefreshAttempt

from .._child_probes import exists, open_fds
from .._litellm_table import claude_entry, table_text

FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "litellm" / "model_prices_sample.json"
TABLE = FIXTURE.read_bytes()
REAL_START = pricing_refresh._start_child
# A proxy password the refresh must never repeat (task 79ba5f70, review finding 5).
CANARY = "canary-proxy-password-7f3a"


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    directory = tmp_path / "data"
    directory.mkdir()
    monkeypatch.setenv("AITEAM_DATA_DIR", str(directory))
    monkeypatch.delenv("AITEAM_PRICING_CATALOG", raising=False)
    return directory


def local_file(data_dir):
    return data_dir / "pricing" / "openai_pricing.json"


def refresh(table=TABLE):
    return pricing_refresh.refresh_catalog("https://example.invalid/table.json", download=lambda url: table)["codex"]


def table_with(change):
    table = decode_table(TABLE)
    change(table)
    return json.dumps(table, default=float).encode()


def reply_of(outcome, *, version=None, skipped_models=None, **diagnostics):
    """A reply as ``refresh_catalog`` writes it: the diagnostics the attempt records, and the reply's own."""
    return {"diagnostics": {"outcome": outcome, "error": None, "error_model": None, "error_status": None,
                            "skipped": {}, **diagnostics},
            "version": version, "skipped_models": skipped_models or {}}


def failed(code, **fields):
    return reply_of("failed", error=code, **fields)


# ---------------------------------------------------------------- choosing the catalog


def test_precedence_is_explicit_then_environment_then_local_then_bundled(data_dir, tmp_path, monkeypatch):
    assert choose_catalog().origin == "bundled"
    assert refresh()["diagnostics"]["outcome"] == "updated"
    local = choose_catalog()
    assert local.origin == "local" and local.catalog.version.startswith("litellm-")
    configured = tmp_path / "configured.json"
    configured.write_text(json.dumps({**bundled_catalog().model_dump(mode="json"), "version": "configured-v1"}))
    monkeypatch.setenv("AITEAM_PRICING_CATALOG", str(configured))
    assert (choose_catalog().origin, load_catalog().version) == ("env", "configured-v1")
    explicit = tmp_path / "explicit.json"
    explicit.write_text(json.dumps({**bundled_catalog().model_dump(mode="json"), "version": "explicit-v1"}))
    assert (choose_catalog(explicit).origin, load_catalog(explicit).version) == ("explicit", "explicit-v1")


@pytest.mark.parametrize("content", [b"{not json", b'{"schema_version": 1}', b"\xff\xfe"],
                         ids=["broken-json", "fails-validation", "not-utf8"])
def test_an_unusable_local_file_falls_back_to_the_bundled_catalog_and_is_logged_once(data_dir, caplog, content):
    local_file(data_dir).parent.mkdir()
    local_file(data_dir).write_bytes(content)
    with caplog.at_level(logging.WARNING, logger="aiteam.services.pricing"):
        first, second = choose_catalog(), choose_catalog()
    assert first == second == PricingCatalogChoice(catalog=bundled_catalog(), origin="bundled", local_problem="invalid")
    assert len([record for record in caplog.records if "unusable" in record.getMessage()]) == 1


def test_a_local_file_older_than_the_bundled_catalog_is_superseded(data_dir):
    bundled = bundled_catalog()
    older = bundled.model_copy(update={
        "version": "litellm-old", "verified_at": bundled.verified_at - timedelta(days=1)})
    pricing_refresh.write_catalog(older, local_file(data_dir))
    assert choose_catalog() == PricingCatalogChoice(catalog=bundled, origin="bundled", local_problem="superseded")


def test_without_a_data_directory_the_bundled_catalog_is_used(tmp_path, monkeypatch):
    monkeypatch.setenv("AITEAM_DATA_DIR", str(tmp_path / "missing"))
    monkeypatch.delenv("AITEAM_PRICING_CATALOG", raising=False)
    assert choose_catalog().origin == "bundled" and not (tmp_path / "missing").exists()
    assert pricing_refresh.read_state() == PricingAutoUpdate()
    assert not (tmp_path / "missing").exists()


def test_the_catalog_in_use_says_how_its_rates_were_verified(data_dir):
    choice = choose_catalog()
    bundled = catalog_in_use(choice)
    assert (bundled.origin, bundled.version) == ("bundled", bundled_catalog().version)
    # A release may re-check the bundle against the public table, so what it holds today is not assumed.
    checked_by_hand = [record for record in choice.catalog.records if rate_verification(record) == "manual"]
    by_hand = choice.model_copy(update={"catalog": choice.catalog.model_copy(update={"records": checked_by_hand})})
    assert checked_by_hand and catalog_in_use(by_hand).verification == "manual"
    refresh()
    local = catalog_in_use(choose_catalog())
    assert (local.origin, local.verification) == ("local", "fetched")
    assert local.version == load_catalog().version and local.verified_at == load_catalog().verified_at


# ---------------------------------------------------------------- refreshing (the child's work)


def test_one_download_updates_both_and_keeps_the_previous_prices_when_one_is_rejected(data_dir):
    claude = json.loads(FIXTURE.with_name("anthropic_sample.json").read_bytes())
    table = json.loads(TABLE) | claude
    calls = []

    def download(url):
        calls.append(url)
        return json.dumps(table).encode()

    def run():
        result = pricing_refresh.refresh_catalog("https://example.invalid/table", download=download)
        return tuple(result[key]["diagnostics"]["outcome"] for key in ("codex", "claude"))

    assert run() == ("updated", "updated")
    assert calls == ["https://example.invalid/table"]
    version = claude_tariff.history().latest["version"]
    assert version.startswith("litellm-")
    assert run() == ("unchanged", "unchanged")
    assert len(list(claude_tariff.catalog_directory().glob("*.json"))) == 1

    table["claude-example"]["input_cost_per_token"] = -1
    table["gpt-6-luna"]["output_cost_per_token"] = 9e-07
    assert run() == ("updated", "failed")
    assert claude_tariff.history().latest["version"] == version
    codex = local_file(data_dir).read_bytes()
    table["claude-example"]["input_cost_per_token"] = 3e-06
    table["gpt-6-luna"]["output_cost_per_token"] = -1
    assert run() == ("failed", "updated")
    assert claude_tariff.history().latest["version"] != version
    assert local_file(data_dir).read_bytes() == codex
    assert len(calls) == 4


def test_a_refresh_writes_a_catalog_that_reads_back_identically(data_dir):
    reply = refresh()
    written = local_file(data_dir)
    assert reply == reply_of("updated", version=load_catalog().version)
    assert json.loads(written.read_text())["version"] == reply["version"]
    assert sorted(path.name for path in written.parent.iterdir()) == ["openai_pricing.json"]
    # Fetched records say so in their notes, read back; the carried bundled ones stay manual.
    verifications = {record.model: rate_verification(record) for record in load_catalog().records}
    assert verifications["gpt-6-luna"] == "fetched" and verifications["codex-mini-latest"] == "manual"


def test_an_unchanged_table_moves_only_the_check_dates(data_dir):
    """The same prices a day later: the version stays (no new catalog), the fetched rates are checked
    again, and a rate LiteLLM does not list keeps the date a person verified it."""
    first = refresh()
    before = load_catalog()
    reply = refresh()
    after = load_catalog()
    assert reply == reply_of("unchanged", version=first["version"]) and after.version == before.version
    assert content_key(after) == content_key(before) and after.verified_at > before.verified_at
    dates = {(record.model, rate_verification(record)): record.verified_at for record in after.records}
    assert dates[("gpt-6-luna", "fetched")] == after.verified_at
    manual = next(record for record in bundled_catalog().records if record.model == "codex-mini-latest")
    assert dates[("codex-mini-latest", "manual")] == manual.verified_at


def test_a_check_keeps_what_a_person_wrote_on_each_band_the_table_confirms(data_dir):
    """Review of release prep (task e48174ca): the check replaced each listed model whole, so the local
    catalog lost the bundled Ultrafast cut-off, input limits, sources and notes, and read "fetched".
    The slice confirms every bundled GPT-6.2 Sol rate: read back from the data directory, each band is
    the bundled one with only its check date moved."""
    refresh()
    written = json.loads(local_file(data_dir).read_text(encoding="utf-8"))
    bundled = json.loads(catalog_text(bundled_catalog()))
    sol = [band for band in written["records"] if band["model"] == "gpt-6.2-sol"]
    was = [band for band in bundled["records"] if band["model"] == "gpt-6.2-sol"]
    assert any(band["effective_until"] for band in was)  # the precondition: a hand-written cut-off
    assert sol == [{**band, "verified_at": written["verified_at"]} for band in was]


def test_a_claude_table_that_confirms_the_bundled_prices_publishes_nothing(data_dir):
    """The table gives an input limit (1000000) where the bundle writes none: before, that alone made a new
    price list whose start of use was the check. The same prices now publish nothing."""
    bundled = claude_pricing.bundled_catalog()
    models = {row.model for row in bundled.records}
    current = {model: claude_entry([row for row in bundled.records if row.model == model and row.effective_from
                                    == max((other.effective_from for other in bundled.records
                                            if other.model == model and other.effective_from), default=None)],
                                   max_input_tokens=1_000_000) for model in models}
    table = table_text(json.loads(TABLE) | current).encode()

    reply = pricing_refresh.refresh_catalog("https://example.invalid/table", download=lambda url: table)["claude"]

    assert reply == reply_of("unchanged", version=bundled.version)
    assert not list(claude_tariff.catalog_directory().glob("*.json"))
    assert claude_tariff.history().latest["in_use_from"] == claude_tariff.first_catalog()["in_use_from"]


def test_a_replace_that_fails_leaves_the_previous_catalog_and_no_temporary_file(data_dir, monkeypatch):
    refresh()
    before = local_file(data_dir).read_bytes()

    def crash(source, target):
        raise OSError("disk full")

    monkeypatch.setattr(atomic_write.os, "replace", crash)
    changed = table_with(lambda table: table["gpt-6-luna"].update(output_cost_per_token=Decimal("9e-07")))
    assert refresh(changed) == failed("write")
    assert local_file(data_dir).read_bytes() == before
    assert sorted(path.name for path in local_file(data_dir).parent.iterdir()) == ["openai_pricing.json"]


@pytest.mark.parametrize("change, code", [
    (lambda table: table["gpt-6.2-sol"].update(input_cost_per_token=Decimal("3e-05")), "rate_jump"),
    (lambda table: table["gpt-5.5"].update(output_cost_per_token=Decimal("1e-07"),
                                           output_cost_per_token_above_272k_tokens=Decimal("1e-07")), "rate_jump"),
    (lambda table: table["gpt-6-luna"].update(output_cost_per_token=Decimal("9e-08")), "rate_order"),
    (lambda table: table.update({"gpt-5.5": {**table["gpt-5.5"], "input_cost_per_token": True}}), "structure"),
], ids=["ten-times-up", "ten-times-down", "output-below-input", "rate-not-a-number"])
def test_a_rejected_table_keeps_the_catalog_in_use(data_dir, change, code):
    refresh()
    before = local_file(data_dir).read_bytes()
    reply = refresh(table_with(change))
    assert (reply["diagnostics"]["outcome"], reply["diagnostics"]["error"]) == ("failed", code)
    assert local_file(data_dir).read_bytes() == before


def test_a_rejected_first_table_leaves_the_bundled_catalog(data_dir):
    reply = refresh(table_with(lambda table: table["gpt-6.2-sol"].update(input_cost_per_token=Decimal("1"))))
    assert reply["diagnostics"]["error"] == "rate_jump" and not local_file(data_dir).exists()
    assert choose_catalog().origin == "bundled"


def test_a_model_with_contradictory_bands_is_left_out_and_named_in_the_reply(data_dir):
    """Long-context rates with an input limit at the threshold would price 272001 tokens and up without end."""
    reply = refresh(table_with(lambda table: table["gpt-6.2-sol"].update(max_input_tokens=272000)))
    assert reply == reply_of("updated", version=load_catalog().version,
                             skipped_models={"gpt-6.2-sol": "contradictory_bands"}, skipped={"contradictory_bands": 1})
    sol = [record for record in load_catalog().records if record.model == "gpt-6.2-sol"]
    assert sol == [record for record in bundled_catalog().records if record.model == "gpt-6.2-sol"]


@pytest.mark.parametrize("error, expected", [
    (httpx.HTTPStatusError("token=secret", request=httpx.Request("GET", "https://x"),
                           response=httpx.Response(404)), failed("http_status", error_status="404")),
    (httpx.ConnectTimeout("http://user:secret@proxy"), failed("timeout")),
    (httpx.ProxyError("http://user:secret@proxy"), failed("proxy")),
    (httpx.ConnectError("secret"), failed("connect")),
    (ImportError("Using SOCKS proxy, but the 'socksio' package is not installed."), failed("proxy")),
], ids=["http-status", "timeout", "proxy", "connect", "socks"])
def test_download_failures_are_recorded_as_codes_without_their_messages(data_dir, error, expected):
    def fail(url):
        raise error

    result = pricing_refresh.refresh_catalog("https://example.invalid/", download=fail)
    assert result == {"codex": expected, "claude": expected}


def serve(monkeypatch, handler):
    """The download's client, answered by ``handler`` (an httpx MockTransport handler)."""
    real_client = httpx.AsyncClient
    monkeypatch.setattr(pricing_refresh.httpx, "AsyncClient",
                        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))


class SlowBody(httpx.AsyncByteStream):
    async def __aiter__(self):
        await asyncio.sleep(75)
        yield b""


async def slow_headers(request):
    await asyncio.sleep(75)
    return httpx.Response(200, content=b"{}")


async def slow_body(request):
    return httpx.Response(200, stream=SlowBody())


@pytest.mark.parametrize("handler", [slow_headers, slow_body], ids=["slow-headers", "empty-body-after-75s"])
def test_the_whole_download_has_one_deadline(data_dir, monkeypatch, handler):
    """Review finding 5: the 60-second check ran only when a chunk arrived; a 75-second empty body passed."""
    monkeypatch.setattr(pricing_refresh, "DOWNLOAD_SECONDS", 0.05)
    serve(monkeypatch, handler)
    started = time.monotonic()
    reply = pricing_refresh.refresh_catalog("https://example.invalid/table.json")["codex"]
    assert reply == failed("timeout") and time.monotonic() - started < 10


class Endless(httpx.AsyncByteStream):
    """400 bytes at a time, without end; counts the chunks taken."""

    def __init__(self):
        self.taken = 0

    async def __aiter__(self):
        while True:
            self.taken += 1
            yield b"x" * 400


def test_an_oversized_table_is_cut_off_within_its_budget(data_dir, monkeypatch):
    monkeypatch.setattr(pricing_refresh, "MAX_TABLE_BYTES", 1000)
    body = Endless()
    asked = []

    def handler(request):
        asked.append(request.headers["Accept-Encoding"])
        return httpx.Response(200, stream=body)

    serve(monkeypatch, handler)
    reply = pricing_refresh.refresh_catalog("https://example.invalid/table.json")["codex"]
    assert reply == failed("too_large")
    assert body.taken == 3  # 400 + 400 kept; the third chunk does not fit what is left and is not kept
    assert asked == ["identity"]


def test_a_compressed_body_is_refused_without_being_decoded(data_dir, monkeypatch):
    """A server ignoring the uncompressed request could send a small body that inflates past any budget.

    Here it inflates to the real table: decoded, it would have been accepted.
    """
    def handler(request):
        return httpx.Response(200, headers={"Content-Encoding": "gzip"}, content=gzip.compress(TABLE))

    serve(monkeypatch, handler)
    reply = pricing_refresh.refresh_catalog("https://example.invalid/table.json")["codex"]
    assert reply["diagnostics"]["error"] == "http" and not local_file(data_dir).exists()


# ---------------------------------------------------------------- when a refresh runs


def choice_of(catalog, origin="bundled", problem=None):
    return PricingCatalogChoice(catalog=catalog, origin=origin, local_problem=problem)


def test_reasons_to_refresh():
    catalog = bundled_catalog()
    # A catalog not checked for a day is due: far sooner than its rates need a review (PRICE_VERIFICATION_MAX_AGE).
    young, old = catalog.verified_at + timedelta(days=1, microseconds=-1), catalog.verified_at + timedelta(days=1)
    assert pricing_refresh.refresh_reason(choice_of(catalog), [], now=young) is None
    assert pricing_refresh.refresh_reason(choice_of(catalog), ["gpt-6-luna"], now=young) == "unpriced"
    # Alias resolution: a priced alias is no gap; the model the catalog names as unpriced is none either.
    spark = catalog.unpriced_models[0].model
    assert pricing_refresh.refresh_reason(choice_of(catalog), [spark], now=young) is None
    assert pricing_refresh.refresh_reason(choice_of(catalog), [], now=old) == "stale"
    assert pricing_refresh.refresh_reason(choice_of(catalog, problem="invalid"), [], now=young) == "local invalid"
    for configured in ("env", "explicit"):
        assert pricing_refresh.refresh_reason(choice_of(catalog, configured), ["gpt-6-luna"], now=old) is None


class FakeChild:
    """Stands in for the one-shot child: replies like ``refresh_catalog``, checked like a real one.

    ``hold`` keeps the reply back until set; ``starts`` counts the children started; ``claude``,
    when set, is Claude's reply (else both reply ``reply_with``).
    """

    def __init__(self, monkeypatch, reply):
        self.starts = 0
        self.reply_with = reply
        self.claude = None
        self.hold: asyncio.Event | None = None
        monkeypatch.setattr(pricing_refresh, "_start_child", self.start)

    @asynccontextmanager
    async def start(self):
        self.starts += 1
        yield self

    async def reply(self, request, keys, *, timeout):
        assert request == {"url": pricing_refresh.TABLE_URL}
        if self.hold is not None:
            await self.hold.wait()
        if isinstance(self.reply_with, Exception):
            raise self.reply_with
        result = {"codex": self.reply_with, "claude": self.claude or self.reply_with}
        if not keys <= result.keys():  # as OneShotChild.reply
            raise OneShotChildError("price table refresh returned a malformed result", kind="malformed")
        return result


FAILED = failed("connect")
UPDATED = reply_of("updated", version="litellm-2026-12-10-0123abcd")


def running():
    return pricing_refresh._current()


async def settle():
    """Until the refresh on this loop has ended, however it ended."""
    task = running()
    if task is not None:
        await asyncio.wait({task})


async def until(condition, timeout=30.0):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "the refresh did not get there"
        await asyncio.sleep(0.01)


async def trigger(models=("gpt-6-luna",)):
    catalog = bundled_catalog()
    pricing_refresh.request_refresh(choice_of(catalog), list(models), now=catalog.verified_at)
    await settle()


async def test_an_unpriced_model_starts_one_attempt_and_a_failure_still_waits_six_hours(data_dir, monkeypatch):
    child = FakeChild(monkeypatch, FAILED)
    clock = [pricing_refresh.utc_now()]
    monkeypatch.setattr(pricing_refresh, "utc_now", lambda: clock[0])
    await trigger()
    state = pricing_refresh.read_state()
    assert child.starts == 1 and state.last_success_at is None
    assert state.last_attempt == PricingRefreshAttempt(started_at=clock[0], outcome="failed", error="connect")
    clock[0] += pricing_refresh.MIN_ATTEMPT_INTERVAL - timedelta(seconds=1)
    await trigger()
    assert child.starts == 1
    clock[0] += timedelta(seconds=1)
    child.reply_with = UPDATED
    await trigger()
    state = pricing_refresh.read_state()
    assert child.starts == 2 and state.last_success_at == clock[0]
    assert state.last_attempt == PricingRefreshAttempt(started_at=clock[0], outcome="updated")


async def test_an_attempt_under_way_never_shows_the_previous_attempts_error(data_dir, monkeypatch):
    """Review finding 4: a retry recorded its own time beside the previous attempt's error."""
    child = FakeChild(monkeypatch, FAILED)
    clock = [pricing_refresh.utc_now()]
    monkeypatch.setattr(pricing_refresh, "utc_now", lambda: clock[0])
    await trigger()
    clock[0] += pricing_refresh.MIN_ATTEMPT_INTERVAL
    child.reply_with, child.hold = UPDATED, asyncio.Event()
    pricing_refresh.request_refresh(choice_of(bundled_catalog()), ["gpt-6-luna"], now=clock[0])
    await until(lambda: child.starts == 2)
    under_way = pricing_refresh.read_state().last_attempt
    assert under_way == PricingRefreshAttempt(started_at=clock[0])  # no outcome, no error yet
    child.hold.set()
    await settle()
    assert pricing_refresh.read_state().last_attempt == PricingRefreshAttempt(started_at=clock[0], outcome="updated")


async def test_account_checks_again_only_after_a_full_day_without_a_price_gap(data_dir, monkeypatch):
    child = FakeChild(monkeypatch, UPDATED)
    clock = [pricing_refresh.utc_now()]
    monkeypatch.setattr(pricing_refresh, "utc_now", lambda: clock[0])
    await trigger(models=())
    assert child.starts == 1
    first = pricing_refresh.read_state().last_attempt
    clock[0] += timedelta(hours=23, minutes=59)
    await trigger(models=())
    assert child.starts == 1
    assert pricing_refresh.read_state().last_attempt == first
    clock[0] += timedelta(minutes=1)
    await trigger(models=())
    assert child.starts == 2 and pricing_refresh.read_state().last_attempt.started_at == clock[0]


async def test_a_claude_check_that_failed_is_retried_after_six_hours_while_codex_was_checked(data_dir, monkeypatch):
    """Both are checked at most daily; a provider not checked for a day may retry after six hours."""
    child = FakeChild(monkeypatch, UPDATED)
    child.claude = FAILED
    clock = [pricing_refresh.utc_now()]
    monkeypatch.setattr(pricing_refresh, "utc_now", lambda: clock[0])
    checked = choice_of(bundled_catalog().model_copy(update={"verified_at": clock[0]}), origin="local")

    async def read():
        pricing_refresh.request_refresh(checked, [], now=clock[0])
        await settle()

    await read()
    assert child.starts == 1 and pricing_refresh.read_state().claude_last_success_at is None
    clock[0] += pricing_refresh.MIN_ATTEMPT_INTERVAL - timedelta(microseconds=1)
    await read()
    assert child.starts == 1
    clock[0] += timedelta(microseconds=1)
    child.claude = UPDATED
    await read()
    assert child.starts == 2 and pricing_refresh.read_state().claude_last_success_at == clock[0]
    clock[0] += pricing_refresh.MIN_ATTEMPT_INTERVAL  # both checked within the day: nothing to retry
    await read()
    assert child.starts == 2


async def test_unwritable_claude_diagnostics_do_not_block_the_download_or_codex(data_dir, monkeypatch):
    # A broken auxiliary file must not prevent the shared attempt and Codex outcome from being saved.
    sidecar = data_dir / "pricing" / "claude-fetch-state.json"
    sidecar.mkdir(parents=True)
    child = FakeChild(monkeypatch, UPDATED)
    await trigger(models=())
    assert child.starts == 1
    assert pricing_refresh.read_state().last_attempt.outcome == "updated"


async def test_a_second_stop_waits_for_the_first_stops_cleanup(data_dir, monkeypatch):
    """Overlapping shutdown paths wait for the same child and both pipes to be reaped."""
    monkeypatch.setattr(one_shot_child, "_BOOT", "import time; time.sleep(30)")  # never replies
    monkeypatch.setattr(pricing_refresh, "STOP_SECONDS", 30.0)  # each stop waits as long as the reaping takes
    started, reaping, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    real_reap, pids = one_shot_child._reap, []

    @asynccontextmanager
    async def start():
        async with REAL_START() as child:
            pids.append(child.pid)
            started.set()
            yield child

    async def held_reap(process):  # the first stop's reaping, held until the second stop is under way
        reaping.set()
        await release.wait()
        await real_reap(process)

    monkeypatch.setattr(pricing_refresh, "_start_child", start)
    monkeypatch.setattr(one_shot_child, "_reap", held_reap)
    before = open_fds()
    pricing_refresh.request_refresh(choice_of(bundled_catalog()), ["gpt-6-luna"], now=bundled_catalog().verified_at)
    await asyncio.wait_for(started.wait(), 30)
    first = asyncio.create_task(pricing_refresh.stop_refresh())
    await asyncio.wait_for(reaping.wait(), 30)
    found = []

    async def shut_down():  # the second stop, then what the process would leave behind as it exits
        await pricing_refresh.stop_refresh()
        found.append((exists(pids[0]), open_fds() <= before))

    shutting = asyncio.create_task(shut_down())
    for _ in range(20):  # a second cancel would end the refresh task, and this stop, within these
        await asyncio.sleep(0)
    release.set()
    await asyncio.wait_for(asyncio.gather(first, shutting), 30)
    await until(lambda: not exists(pids[0]))  # however it went, the child is reaped before the test ends
    assert found == [(False, True)], "the second stop returned while the child or a pipe to it was left"


async def test_concurrent_reads_start_a_single_refresh(data_dir, monkeypatch):
    child = FakeChild(monkeypatch, UPDATED)
    catalog = bundled_catalog()
    for _ in range(5):
        pricing_refresh.request_refresh(choice_of(catalog), ["gpt-6-luna"], now=catalog.verified_at)
    await settle()
    assert child.starts == 1


@pytest.mark.parametrize("reply", [
    OneShotChildError("price table refresh killed after 120.0s", kind="timeout"),
    {**UPDATED, "version": None, "diagnostics": {**UPDATED["diagnostics"], "error": "connect"}},
    failed("not-a-code"),
    reply_of("updated", version="v", skipped_models={"gpt-x": "no-such-reason"}, skipped={"no-such-reason": 1}),
    reply_of("updated", version="v", skipped_models={"gpt-x": "contradictory_bands"}),
    failed("rate_jump", error_model=f"gpt-6 {CANARY}"),
    failed("http_status", error_status=404),  # the label the state keeps is text; nothing is converted
    failed("connect", skipped={"contradictory_bands": True}),
    reply_of(None, version="v"),
    {key: value for key, value in UPDATED.items() if key != "skipped_models"},
    {**UPDATED, "detail": "anything"},
], ids=["killed", "contradicts-itself", "unknown-code", "unknown-skip-reason", "uncounted-skip",
        "unchecked-model-name", "status-as-number", "count-as-bool", "no-outcome", "missing-a-key",
        "an-unknown-key"])
async def test_a_child_that_breaks_is_recorded_as_a_child_failure(data_dir, monkeypatch, reply):
    FakeChild(monkeypatch, reply)
    await trigger()
    assert pricing_refresh.read_state().last_attempt.error == "child"


def every_reply():
    """Each reply the child's own builder makes, over every outcome, code, named model, status and left-out set."""
    # "gpt c" is not a model name: counted, never named.
    left_out = {"gpt-a": "contradictory_bands", "gpt-b": "other_threshold", "gpt c": "other_threshold"}
    for outcome, error, model, status, skipped_models in itertools.product(
        ("updated", "unchanged", "failed"), (None, *get_args(CatalogRefreshError)), (None, "gpt-6.2-sol"),
        (None, "404"), ({}, left_out),
    ):
        version = None if outcome == "failed" else "litellm-2026-12-10-0123abcd"
        try:
            yield pricing_refresh._reply(outcome, version=version, error=error, error_model=model, error_status=status,
                                         skipped_models=skipped_models)
        except ValidationError:  # not a reply the child can make
            continue


async def test_every_reply_the_parent_accepts_is_recorded_and_reads_back(data_dir, monkeypatch, caplog):
    """Review of task 79ba5f70: the reply and the attempt each checked the same diagnostics, apart; a reply
    could then pass the parent's check and its attempt fail to be written, left without an outcome."""
    replies = list(every_reply())
    assert len(replies) == 2 * 2 + 12 * 2 * 2  # updated or unchanged x left-out; each code x model x left-out
    child = FakeChild(monkeypatch, None)
    clock = [pricing_refresh.utc_now()]
    monkeypatch.setattr(pricing_refresh, "utc_now", lambda: clock[0])
    with caplog.at_level(logging.WARNING, logger=pricing_refresh.__name__):
        for reply in replies:
            child.reply_with = json.loads(json.dumps(reply))  # as it crosses the pipe
            clock[0] += pricing_refresh.MIN_ATTEMPT_INTERVAL
            await trigger()
            state = pricing_refresh.read_state()  # read back from the file
            assert state.last_attempt is not None and state.last_attempt.started_at == clock[0], reply
            assert state.last_attempt.model_dump(mode="json", exclude={"started_at"}) == reply["diagnostics"]
            assert (state.last_success_at == clock[0]) == (reply["diagnostics"]["error"] is None)
    # Each reply accepted, each attempt written: neither the parent's check nor the task's last resort spoke.
    assert "refresh child failed" not in caplog.text and ") broke: " not in caplog.text


async def test_models_left_out_are_logged_by_the_parent(data_dir, monkeypatch, caplog):
    FakeChild(monkeypatch, reply_of("updated", version=UPDATED["version"],
                                    skipped_models={"gpt-6.2-sol": "contradictory_bands"},
                                    skipped={"contradictory_bands": 3}))
    with caplog.at_level(logging.WARNING, logger=pricing_refresh.__name__):
        await trigger()
    assert "3 contradictory_bands" in caplog.text and "gpt-6.2-sol (contradictory_bands)" in caplog.text
    assert pricing_refresh.read_state().last_attempt.skipped == {"contradictory_bands": 3}


async def test_legacy_preference_is_ignored_but_the_attempt_clock_is_respected(data_dir, monkeypatch):
    child = FakeChild(monkeypatch, UPDATED)
    started = pricing_refresh.utc_now()
    clock = [started + timedelta(hours=5)]
    monkeypatch.setattr(pricing_refresh, "utc_now", lambda: clock[0])
    path = pricing_refresh.state_path()
    path.parent.mkdir()
    path.write_text(json.dumps({"enabled": False, "last_attempt": {
        "started_at": started.isoformat(), "outcome": "failed", "error": "timeout",
    }}))
    await trigger()
    assert child.starts == 0 and pricing_refresh.read_state().last_attempt.error == "timeout"
    clock[0] += timedelta(hours=1)
    await trigger()
    assert child.starts == 1 and "enabled" not in json.loads(path.read_bytes())


def test_an_unreadable_state_reads_as_never_tried(data_dir):
    pricing_refresh.state_path().parent.mkdir()
    pricing_refresh.state_path().write_text('{"last_attempt": "invalid"}')
    assert pricing_refresh.read_state() == PricingAutoUpdate()


# ---------------------------------------------------------------- nothing an exception says is kept


@pytest.mark.parametrize("child", ["crashes", "reports"])
async def test_a_proxy_password_reaches_neither_the_log_nor_the_state_file(data_dir, monkeypatch, caplog, child):
    """Review finding 5: the child's stderr tail, a proxy URL with its password in it, went into the log."""
    monkeypatch.setattr(pricing_refresh, "_start_child", REAL_START)
    proxy = f"http://refresher:{CANARY}@127.0.0.1:9"
    if child == "crashes":  # dies with the proxy URL in its traceback
        monkeypatch.setattr(one_shot_child, "_BOOT", f"raise SystemExit('httpx.ProxyError: {proxy}')")
    else:  # the real child, its download refused at a closed loopback port behind that proxy
        for name in ("NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("HTTPS_PROXY", proxy)
        monkeypatch.setattr(pricing_refresh, "TABLE_URL", "https://example.invalid/table.json")
    with caplog.at_level(logging.DEBUG):
        await trigger()
    attempt = pricing_refresh.read_state().last_attempt
    assert attempt.outcome == "failed" and attempt.error in ({"child"} if child == "crashes" else {"proxy", "connect"})
    assert CANARY not in caplog.text
    assert CANARY not in pricing_refresh.state_path().read_text(encoding="utf-8")


def _priced_entry(**changes):
    return {"litellm_provider": "openai", "mode": "chat", "max_input_tokens": 400000,
            "input_cost_per_token": 0.000001, "output_cost_per_token": 0.000002, **changes}


async def test_a_model_name_from_the_table_is_passed_on_only_when_it_is_a_model_name(data_dir, monkeypatch, caplog):
    """Review of task 79ba5f70: an upstream model's name went into the log and the state file as it was."""
    marked = f"gpt-6 <{CANARY}>"
    table = json.dumps({
        **json.loads(TABLE),
        f"codex-model-x {CANARY}": _priced_entry(
            max_input_tokens=272000, input_cost_per_token_above_272k_tokens=0.000002,
            output_cost_per_token_above_272k_tokens=0.000004),  # left out
        marked: _priced_entry(input_cost_per_token="cheap"),  # rejects the table, naming this model
    }).encode()
    reply = refresh(table)
    assert reply == failed("structure", skipped={"contradictory_bands": 1})
    FakeChild(monkeypatch, reply)
    with caplog.at_level(logging.DEBUG):
        await trigger()
    assert pricing_refresh.read_state().last_attempt == PricingRefreshAttempt(
        started_at=pricing_refresh.read_state().last_attempt.started_at, outcome="failed", error="structure",
        skipped={"contradictory_bands": 1})
    assert CANARY not in caplog.text and CANARY not in pricing_refresh.state_path().read_text(encoding="utf-8")
    assert "the table was not in the expected format" in caplog.text  # the code, in fixed words


async def test_a_failure_names_its_model_when_the_name_is_a_model_name(data_dir, monkeypatch, caplog):
    reply = refresh(table_with(lambda table: table["gpt-6.2-sol"].update(input_cost_per_token=Decimal("1"))))
    assert reply == failed("rate_jump", error_model="gpt-6.2-sol")
    FakeChild(monkeypatch, reply)
    with caplog.at_level(logging.WARNING, logger=pricing_refresh.__name__):
        await trigger()
    assert pricing_refresh.read_state().last_attempt.error_model == "gpt-6.2-sol"
    assert "rate_jump: a rate moved more than tenfold against the catalog in use (gpt-6.2-sol)" in caplog.text


async def test_a_table_whose_every_model_was_left_out_says_why_and_how_many(data_dir, monkeypatch, caplog):
    """Review of task 79ba5f70: only "no usable model" was kept, the bands' reason was lost."""
    contradictory = _priced_entry(max_input_tokens=272000, input_cost_per_token_above_272k_tokens=0.000002,
                                  output_cost_per_token_above_272k_tokens=0.000004)
    reply = refresh(json.dumps({"gpt-a": contradictory, "gpt-b": contradictory}).encode())
    assert reply == failed("structure", skipped_models={"gpt-a": "contradictory_bands", "gpt-b": "contradictory_bands"},
                           skipped={"contradictory_bands": 2})
    FakeChild(monkeypatch, reply)
    with caplog.at_level(logging.WARNING, logger=pricing_refresh.__name__):
        await trigger()
    attempt = pricing_refresh.read_state().last_attempt
    assert (attempt.error, attempt.skipped) == ("structure", {"contradictory_bands": 2})
    assert "2 contradictory_bands" in caplog.text


async def test_a_state_file_error_is_logged_by_its_type_only(data_dir, monkeypatch, caplog):
    """Review of task 79ba5f70: the background task's last-resort log printed the exception and its traceback."""
    FakeChild(monkeypatch, UPDATED)

    def write(path, text):
        raise PermissionError(f"cannot replace {path}: proxy http://refresher:{CANARY}@127.0.0.1:9")

    monkeypatch.setattr(pricing_refresh, "_write", write)
    with caplog.at_level(logging.DEBUG):
        await trigger()
    assert "broke: PermissionError" in caplog.text and CANARY not in caplog.text
