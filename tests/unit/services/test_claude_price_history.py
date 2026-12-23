"""Price the request at its first time, independently of replay and of the quarter it lands in."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from io import BufferedReader
from pathlib import Path

import pytest

from aiteam import atomic_write, file_lock
from aiteam.api.usage_parse_child import measure_file
from aiteam.clock import utc_now
from aiteam.services import claude_pricing, claude_tariff, pricing_refresh
from aiteam.services.token_attribution import TranscriptUsageCursor, parse_transcript_usage

CHANGE = datetime(2026, 12, 20, 10, 5, 1, 500_000, tzinfo=UTC)
VERIFIED_DAY = datetime(2026, 12, 16, tzinfo=UTC)  # Verified at 18:20:46 UTC, effective from midnight.
MODEL = "claude-opus-5-5"


@pytest.fixture(autouse=True)
def price_data(tmp_path, monkeypatch):
    monkeypatch.setenv("AITEAM_DATA_DIR", str(tmp_path))


def install(at, price, *, model=MODEL, only_model=False):
    catalog = claude_pricing.bundled_catalog().model_dump(mode="json")
    record = next(item for item in catalog["records"] if item["model"] == MODEL and item["speed"] == "standard")
    record.update(model=model, verified_at=at.isoformat())
    record["rates"].update(input=str(price), output=str(price * 5))
    if only_model:
        catalog["records"] = [record]
    catalog["version"] = f"test-{price}"
    claude_pricing.save_catalog(claude_pricing.parse_catalog(json.dumps(catalog)), clock=lambda: at)


def append(path, request, moment, *, model=MODEL, tokens=1):
    with path.open("a", encoding="utf-8") as file:
        print(json.dumps({
            "type": "assistant", "requestId": request, "timestamp": moment.isoformat() if moment else None,
            "message": {"model": model, "usage": {
                "input_tokens": tokens, "output_tokens": 0, "speed": "standard",
                "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
            }},
        }), file=file)


def price(usage):
    row, = usage["buckets"]
    return tuple(row[-2:])


def test_upgraded_bundle_prices_an_existing_and_a_new_model_without_writing(tmp_path):
    # The old table contained Opus at 7, and no Fable prices. The computer is still offline.
    install(VERIFIED_DAY - timedelta(hours=2), 7, only_model=True)
    folder = claude_tariff.catalog_directory()
    before = {p.name: p.read_bytes() for p in folder.iterdir()}
    source = tmp_path / "upgrade.jsonl"
    append(source, "opus", VERIFIED_DAY)
    append(source, "fable", VERIFIED_DAY, model="claude-fable-5-1")

    usage = TranscriptUsageCursor().advance(source)
    assert {row[1]: row[-2:] for row in usage["buckets"]} == {
        MODEL: (4_000_000, 1), "claude-fable-5-1": (10_000_000, 1),
    }
    assert measure_file(str(source))["usage"] == usage
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == before


def test_upgrade_keeps_the_latest_download_for_models_the_bundle_lacks(tmp_path):
    install(VERIFIED_DAY - timedelta(days=2), 6, model="download-only")
    install(VERIFIED_DAY - timedelta(hours=1), 7, model="download-only")
    source = tmp_path / "local.jsonl"
    append(source, "retained", VERIFIED_DAY, model="download-only")
    assert price(parse_transcript_usage(source)) == (7_000_000, 1)


def test_requests_before_the_verification_day_retain_their_download(tmp_path):
    install(VERIFIED_DAY - timedelta(hours=1), 7)
    source = tmp_path / "boundary.jsonl"
    append(source, "earlier", VERIFIED_DAY - timedelta(microseconds=1))
    append(source, "midnight", VERIFIED_DAY)
    earlier, midnight = measure_file(str(source))["usage"]["buckets"]
    assert earlier[-2:] == (7_000_000, 1)
    assert midnight[-2:] == (4_000_000, 1)


def test_a_later_download_on_the_verification_day_takes_precedence(tmp_path):
    install(VERIFIED_DAY - timedelta(days=1), 7)
    morning = VERIFIED_DAY + timedelta(hours=3)
    install(morning, 6)
    source = tmp_path / "morning.jsonl"
    append(source, "before", morning - timedelta(microseconds=1))
    append(source, "after", morning)
    before, after = parse_transcript_usage(source)["buckets"]
    assert before[-2:] == (4_000_000, 1)
    assert after[-2:] == (6_000_000, 1)
    assert claude_pricing.catalog_in_use().version == "test-6"


def test_refresh_still_refuses_to_publish_before_the_first_catalog(monkeypatch):
    day_before = VERIFIED_DAY - timedelta(days=1)
    monkeypatch.setattr(pricing_refresh, "utc_now", lambda: day_before)
    sample = Path(__file__).parents[2] / "fixtures/litellm/anthropic_sample.json"
    result = pricing_refresh.refresh_catalog("local-table", download=lambda _: sample.read_bytes())["claude"]
    assert result["diagnostics"]["error"] == "structure"
    assert not claude_tariff.catalog_directory().exists()


def test_newly_verified_bundle_unblocks_a_twelvefold_correction_on_the_next_refresh(monkeypatch):
    install(VERIFIED_DAY - timedelta(days=1), 48, only_model=True)
    entry = {"litellm_provider": "anthropic", "mode": "chat",
             "input_cost_per_token": "0.000004", "output_cost_per_token": "0.000020"}
    body = json.dumps({MODEL: entry, "new-arrival": entry}).encode()

    def refresh(moment):
        monkeypatch.setattr(pricing_refresh, "utc_now", lambda: moment)
        return pricing_refresh.refresh_catalog("local-table", download=lambda _: body)["claude"]["diagnostics"]

    # The same correction is too large against the download, but matches the newly checked bundle.
    assert refresh(VERIFIED_DAY - timedelta(seconds=1))["error"] == "rate_jump"
    assert refresh(VERIFIED_DAY + timedelta(hours=1))["outcome"] == "updated"
    assert "new-arrival" in {row["model"] for row in claude_tariff.history().latest["records"]}


def test_first_known_price_fills_an_old_request_even_in_a_live_cursor(tmp_path):
    transcript = tmp_path / "new.jsonl"
    cursor = TranscriptUsageCursor()
    append(transcript, "early", CHANGE - timedelta(days=1), model="claude-new")
    assert price(cursor.advance(transcript)) == (None, 0)
    install(CHANGE, 2, model="claude-new")
    install(CHANGE + timedelta(hours=6), 5, model="claude-new")
    assert price(parse_transcript_usage(transcript)) == (2_000_000, 1)
    assert price(cursor.advance(transcript)) == (2_000_000, 1)
    assert price(measure_file(str(transcript))["usage"]) == (2_000_000, 1)


def test_first_coverage_is_not_lost_when_the_displayed_catalog_version_returns(tmp_path):
    # Same UTC day and rates in the first and third snapshots, with a new model only in the second one.
    transcript = tmp_path / "short-lived.jsonl"
    append(transcript, "early", CHANGE - timedelta(days=3), model="temporary")
    install(CHANGE, 6)
    cursor = TranscriptUsageCursor()
    assert price(cursor.advance(transcript)) == (None, 0)
    install(CHANGE + timedelta(hours=6), 3, model="temporary")
    install(CHANGE + timedelta(hours=12), 6)
    assert price(parse_transcript_usage(transcript)) == (3_000_000, 1)
    assert price(cursor.advance(transcript)) == (3_000_000, 1)


@pytest.mark.asyncio
async def test_growing_a_cell_during_a_lost_price_period_keeps_the_settled_amount(tmp_path):
    from sqlalchemy import select

    from aiteam.services.usage_buckets import as_claude_buckets
    from aiteam.storage.connection import get_engine, get_session, init_db
    from aiteam.storage.models import PricingUsageBucketModel as Price
    from aiteam.storage.models import UsageTimeBucketModel as Usage
    from aiteam.storage.usage_buckets import UsageBucketStore
    from aiteam.types import HarnessId

    source = tmp_path / "growing.jsonl"
    url = f"sqlite+aiosqlite:///{tmp_path / 'ledger.sqlite'}"
    await init_db(url)

    async def record():
        usage = parse_transcript_usage(source)
        buckets, quotes = as_claude_buckets(usage["buckets"])
        await UsageBucketStore(url).write_agent(
            "source", harness=HarnessId.CLAUDE_CODE, buckets=buckets, pricing=quotes,
        )
        async with get_session(url) as session:
            price_row = (await session.execute(select(Price.amount_pico_usd, Price.priced_requests))).one()
            return (await session.scalar(select(Usage.requests)), *price_row)

    try:
        install(CHANGE, 7)
        append(source, "one", CHANGE + timedelta(seconds=1))
        assert await record() == (1, 7_000_000, 1)
        active, = claude_tariff.catalog_directory().glob("*.json")
        active.write_bytes(b"damaged")
        append(source, "two", CHANGE + timedelta(seconds=2))
        assert await record() == (2, 7_000_000, 1)
    finally:
        await get_engine(url).dispose()


def test_publication_timeout_never_turns_a_real_request_into_an_empty_transcript(tmp_path, monkeypatch):
    transcript = tmp_path / "active.jsonl"
    append(transcript, "live", CHANGE)

    def busy(*args, **kwargs):
        raise TimeoutError

    with monkeypatch.context() as blocked:
        blocked.setattr(claude_tariff, "wait_for_release", busy)
        parsed = parse_transcript_usage(transcript)
        assert parsed and parsed["api_calls"] == 1
        assert measure_file(str(transcript))["signature"] is None  # eligible for retry, not a no-usage verdict
    assert price(measure_file(str(transcript))["usage"]) == (4_000_000, 1)


def test_corrupt_download_preserves_previous_snapshot_and_does_not_poison_other_periods(tmp_path):
    install(CHANGE, 6)
    previous, = claude_tariff.catalog_directory().glob("*.json")
    install(CHANGE + timedelta(hours=6), 7)
    latest, = set(claude_tariff.catalog_directory().glob("*.json")) - {previous}
    assert claude_pricing.catalog_in_use().version == "test-7"
    latest.write_bytes(b'{"in_use_from":')
    status = claude_pricing.catalog_in_use()
    assert status.version == "test-6" and status.local_problem == "invalid"
    transcript = tmp_path / "after.jsonl"
    append(transcript, "earlier", CHANGE + timedelta(hours=1))
    assert price(parse_transcript_usage(transcript)) == (6_000_000, 1)
    # The unreadable interval cannot inherit an earlier rate. A later valid
    # period resumes pricing without erasing that boundary.
    append(transcript, "during", CHANGE + timedelta(hours=7))
    install(CHANGE + timedelta(hours=8), 8)
    append(transcript, "later", CHANGE + timedelta(hours=9))
    earlier, unknown, later = parse_transcript_usage(transcript)["buckets"]
    assert earlier[-2:] == (6_000_000, 1)
    assert len(unknown) == 8 and unknown[7] == 1
    assert later[-2:] == (8_000_000, 1)


def test_a_temporary_read_failure_is_retried_without_reinstalling_the_file(tmp_path, monkeypatch):
    install(CHANGE, 7)
    target, = claude_tariff.catalog_directory().glob("*.json")
    transcript = tmp_path / "recovered.jsonl"
    append(transcript, "later", CHANGE + timedelta(seconds=1))
    read = Path.read_bytes

    def unavailable(path):
        if path == target:
            raise PermissionError
        return read(path)

    with monkeypatch.context() as blocked:
        blocked.setattr(Path, "read_bytes", unavailable)
        assert claude_tariff.history().invalid
    assert price(parse_transcript_usage(transcript)) == (7_000_000, 1)


def test_a_request_seen_during_publication_gets_the_same_price_on_replay(tmp_path, monkeypatch):
    # Reproduce a stalled rename between choosing a start time and making the new price readable.
    sample = Path(__file__).parents[2] / "fixtures/litellm/anthropic_sample.json"
    incoming = json.loads(sample.read_bytes())["claude-example"]
    body = json.dumps({MODEL: incoming}).encode()
    transcript = tmp_path / "during.jsonl"
    pending, publish = threading.Event(), threading.Event()
    waiting = threading.Event()
    replace, lock_held = atomic_write.os.replace, file_lock.lock_held

    def observe_reader(path):
        held = lock_held(path)
        if held and path.name == claude_tariff.PUBLICATION_LOCK:
            waiting.set()
        return held

    def slow_disk(source, target):
        if Path(target).parent == claude_tariff.catalog_directory():
            pending.set()
            assert publish.wait(10)
        return replace(source, target)

    monkeypatch.setattr(atomic_write.os, "replace", slow_disk)
    monkeypatch.setattr(file_lock, "lock_held", observe_reader)
    with ThreadPoolExecutor(max_workers=2) as pool:
        writing = pool.submit(pricing_refresh.refresh_catalog, "local-table", download=lambda _: body)
        try:
            assert pending.wait(10)
            append(transcript, "new", utc_now())
            reading = pool.submit(TranscriptUsageCursor().advance, transcript)
            # Reading must not commit an old quote for the newly activated period.
            assert waiting.wait(5) and not reading.done()
        finally:
            publish.set()
        assert writing.result()["claude"]["diagnostics"]["outcome"] == "updated"
        assert price(reading.result()) == price(parse_transcript_usage(transcript)) == (2_000_000, 1)


def test_live_and_replayed_requests_straddle_a_price_change_in_the_same_quarter(tmp_path):
    transcript = tmp_path / "main.jsonl"
    cursor = TranscriptUsageCursor()
    append(transcript, "first", None)
    append(transcript, "first", CHANGE - timedelta(microseconds=1))
    assert price(cursor.advance(transcript)) == (4_000_000, 1)

    install(CHANGE, 6)
    append(transcript, "second", CHANGE)
    append(transcript, "first", CHANGE + timedelta(seconds=1), tokens=3)
    # The first response still costs 4 per million, even though its last line arrived after the change.
    assert price(cursor.advance(transcript)) == (18_000_000, 2)
    install(CHANGE + timedelta(minutes=2), 8)
    append(transcript, "third", CHANGE + timedelta(minutes=3))
    expected = (26_000_000, 3)
    assert price(cursor.advance(transcript)) == expected
    assert price(parse_transcript_usage(transcript)) == expected
    assert price(measure_file(str(transcript))["usage"]) == expected


def test_a_request_appended_during_read_waits_for_the_next_price_snapshot(tmp_path, monkeypatch):
    transcript = tmp_path / "growing.jsonl"
    cursor = TranscriptUsageCursor()
    install(CHANGE - timedelta(seconds=1), 3)
    append(transcript, "before", CHANGE - timedelta(microseconds=1))
    open_file = Path.open

    class GrowingTranscript(BufferedReader):
        def __iter__(self):
            # The first row is already priced when this reader resumes.
            yield self.readline()
            install(CHANGE, 6)
            append(transcript, "after", CHANGE)
            yield from iter(self.readline, b"")

    def open_growing_transcript(path, mode="r", *args, **kwargs):
        if path == transcript and mode == "rb":
            return GrowingTranscript(open_file(path, mode, buffering=0))
        return open_file(path, mode, *args, **kwargs)

    with monkeypatch.context() as growing:
        growing.setattr(Path, "open", open_growing_transcript)
        initial = cursor.advance(transcript)
    assert price(initial) == (3_000_000, 1)
    assert initial["api_calls"] == 1

    updated = cursor.advance(transcript)
    assert price(updated) == (9_000_000, 2)
    assert updated["api_calls"] == 2
    assert updated == measure_file(str(transcript))["usage"]


def test_a_model_is_covered_since_the_period_that_quotes_more_of_it():
    """A new model or a rate that was missing is new coverage; another amount, or another model's, is not."""
    install(CHANGE, 5, model="late-model")
    assert claude_tariff.history().covered_since()["late-model"] == CHANGE.timestamp()
    assert claude_tariff.history().covered_since()["claude-fable-5-1"] == float("-inf")  # the bundle's from the start

    install(CHANGE + timedelta(days=1), 6, model="late-model")
    install(CHANGE + timedelta(days=2), 6, model="another")
    assert "late-model" not in {row["model"] for row in claude_tariff.history().latest["records"]}
    assert claude_tariff.history().covered_since()["late-model"] == CHANGE.timestamp()

    listed_again = CHANGE + timedelta(days=3)
    install(listed_again, 6, model="late-model")
    assert claude_tariff.history().covered_since()["late-model"] == listed_again.timestamp()


def test_an_unreadable_period_covers_nothing_and_is_logged_once(caplog):
    install(CHANGE, 5, model="late-model")
    install(CHANGE + timedelta(days=1), 5, model="broken-with-its-file")
    *_, broken = sorted(claude_tariff.catalog_directory().glob("*.json"))
    broken.write_text("{")

    covered = [claude_tariff.history().covered_since() for _ in range(3)]

    assert "broken-with-its-file" not in covered[0]
    assert [each["late-model"] for each in covered] == [CHANGE.timestamp()] * 3
    assert sum("Unreadable Claude price period" in record.message for record in caplog.records) == 1
