"""Use the offline CLI and independent SQLite ledgers to refresh an earlier import."""

from __future__ import annotations

import gzip
import json
from datetime import timedelta

from aiteam.services.claude_tariff import first_catalog
from aiteam.services.usage_archive import read_archive
from aiteam.storage.connection import get_session
from aiteam.storage.models import PricingUsageBucketModel, UsageTimeBucketModel

from .usage_transfer_helpers import QUARTER, CodexReply, Machine

_AMOUNT = 187_500_013
_MODEL = "claude-example"


def _amounts(machine: Machine) -> list[tuple]:
    return machine.sql(
        "SELECT harness, requests, amount_pico_usd, priced_requests, assumed_tier_requests "
        "FROM usage_time_buckets LEFT JOIN pricing_usage_buckets "
        "USING (source_id, bucket_epoch, model, service_tier, origin_node) ORDER BY harness",
    )


async def test_new_export_fills_claude_amounts_in_the_same_computers_old_import(tmp_path):
    # Given both harnesses were measured, and the earlier format had no Claude amount or catalog.
    source = await Machine.create(tmp_path / "source")
    destination = await Machine.create(tmp_path / "destination")
    await source.record_codex(CodexReply("example-codex", 1_000))
    agent_id = await source.claude_agent("example-claude")
    key = dict(source_id=agent_id, bucket_epoch=int(QUARTER.timestamp()), model=_MODEL, service_tier="standard")
    async with get_session(source.url) as db:
        db.add(UsageTimeBucketModel(**key, harness="claude-code", requests=2, input_tokens=17, measured_at=QUARTER))

    previous = source.export(tmp_path / "previous.jsonl.gz", hardware="example-machine", exported_at=QUARTER)
    first, *rows = gzip.decompress(previous.read_bytes()).splitlines(keepends=True)
    legacy_header = json.loads(first)
    legacy_header.pop("claude_first_catalog", None)
    previous.write_bytes(gzip.compress((json.dumps(legacy_header) + "\n").encode() + b"".join(rows)))
    assert "新增 3 次请求" in destination.import_file(previous, "Source")
    assert _amounts(destination) == [("claude-code", 2, None, None, None), ("codex", 1, 10_000_000_000, 1, 0)]

    # When the same computer exports the priced cell, both snapshots share the original usage keys.
    async with get_session(source.url) as db:
        db.add(PricingUsageBucketModel(**key, amount_pico_usd=_AMOUNT, priced_requests=1, assumed_tier_requests=0))
    priced = source.export(
        tmp_path / "priced.jsonl.gz", hardware="example-machine", exported_at=QUARTER + timedelta(minutes=1),
    )
    archive = read_archive(priced)
    assert archive.first_catalog == legacy_header["first_catalog"]
    assert archive.claude_first_catalog == first_catalog()

    # Then the new amount and its provenance are visible on disk without counting requests again.
    assert "新增 0 次请求" in destination.import_file(priced, "Source")
    assert _amounts(destination) == [("claude-code", 2, _AMOUNT, 1, 0), ("codex", 1, 10_000_000_000, 1, 0)]
    [(catalog, requests)] = destination.sql("SELECT first_catalog, requests FROM usage_imports")
    assert requests == 3
    assert json.loads(catalog) == {**archive.first_catalog, "claude": archive.claude_first_catalog}

    # A replay leaves the ledgers byte-for-byte identical and withdrawal removes both amounts.
    facts = destination.snapshot()
    assert "新增 0 次请求" in destination.import_file(priced, "Source")
    assert destination.snapshot() == facts
    destination.remove("Source")
    assert _amounts(destination) == []


async def test_a_claude_only_price_history_keeps_the_fields_older_readers_expect(tmp_path):
    from aiteam.services.pricing_usage_series import pricing_usage_series
    from aiteam.types import SeriesQuery, UsageScope, UsageSeriesGrain, UsageSeriesGrouping

    source = await Machine.create(tmp_path / "source")
    destination = await Machine.create(tmp_path / "destination")
    agent = await source.claude_agent("only-claude")
    key = dict(source_id=agent, bucket_epoch=int(QUARTER.timestamp()), model=_MODEL, service_tier="standard")
    async with get_session(source.url) as db:
        db.add(UsageTimeBucketModel(**key, harness="claude-code", requests=1, measured_at=QUARTER))
        db.add(PricingUsageBucketModel(**key, amount_pico_usd=0, priced_requests=1, assumed_tier_requests=0))

    archive = source.export(tmp_path / "claude.jsonl.gz", hardware="claude-only", exported_at=QUARTER)
    assert "新增 1 次请求" in destination.import_file(archive, "Claude only")
    [(history,)] = destination.sql("SELECT first_catalog FROM usage_imports")
    period = json.loads(history)
    # Readers before host-specific catalogs require these two top-level keys on a shared database.
    assert {key: period[key] for key in ("version", "in_use_from")} == first_catalog()
    query = SeriesQuery(UsageSeriesGrain.DAY, 7, UsageSeriesGrouping.MODEL, UsageScope())
    series = await pricing_usage_series(destination.url, query, now=QUARTER + timedelta(days=1))
    assert series.catalog_version is None and series.catalog_versions == []
    assert [(row.harness, row.version) for row in series.first_catalogs] == [
        ("claude-code", first_catalog()["version"]),
    ]
