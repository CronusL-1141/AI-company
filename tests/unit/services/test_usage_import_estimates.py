"""Archived usage stays in the overview when the account page estimates capacity."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import product
from pathlib import Path

from aiteam.storage.connection import get_session
from aiteam.storage.models import PricingUsageBucketModel, UsageTimeBucketModel
from aiteam.storage.repository import StorageRepository
from aiteam.sync import node
from aiteam.usage_tally import USAGE_BUCKET_SECONDS, bucket_of

from .._codex_plan import WEEK, account_key, new_database, new_recorder, observe, page, served, session, write

_BUCKETS_PER_WINDOW = 48
_REQUESTS_PER_BUCKET = 2_000
_PRICE_PER_BUCKET = 125_000_000_000_000
_CLAUDE_PRICE_PER_BUCKET = 751_000_000_000_000


async def _seed_remote_buckets(url: str, sampled_at: datetime, window_start: datetime) -> None:
    """Settled buckets for both harnesses, inside and before the local quota window."""
    await new_database(url)
    repo = StorageRepository(db_url=url)
    claude = await repo.create_agent(
        team_id="team-leader", name="Leader", role="leader", source="hook",
        session_id="remote-claude", harness="claude-code",
    )
    sources = (("codex", "remote-codex", _PRICE_PER_BUCKET), ("claude-code", claude.id, _CLAUDE_PRICE_PER_BUCKET))
    boundaries = (bucket_of(sampled_at), bucket_of(window_start))
    offsets = range(1, _BUCKETS_PER_WINDOW + 1)
    async with get_session(url) as db:
        for (harness, source, price), boundary, offset in product(sources, boundaries, offsets):
            epoch = boundary - offset * USAGE_BUCKET_SECONDS
            key = dict(source_id=source, bucket_epoch=epoch, model="example", service_tier="default")
            db.add(UsageTimeBucketModel(
                **key, requests=_REQUESTS_PER_BUCKET, input_tokens=100_000_000, harness=harness,
                measured_at=datetime.fromtimestamp(epoch, UTC),
            ))
            db.add(PricingUsageBucketModel(
                **key, amount_pico_usd=price, priced_requests=_REQUESTS_PER_BUCKET, assumed_tier_requests=0,
            ))


def _ledger(db_path: Path, *, local_buckets_only: bool = False) -> dict[str, list[tuple]]:
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        rows = {table: db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall() for table in (
            "codex_usage_observations", "codex_usage_charges", "pricing_catalog_periods",
        )}
        bucket_filter = "WHERE origin_node = ''" if local_buckets_only else ""
        for table in ("usage_time_buckets", "pricing_usage_buckets"):
            rows[table] = db.execute(f"SELECT * FROM {table} {bucket_filter} ORDER BY rowid").fetchall()
    return rows


def _import_totals(db_path: Path, computer: str, window_start: datetime) -> list[tuple]:
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(
            "SELECT u.bucket_epoch >= ?, u.harness, count(*), sum(u.requests), sum(p.amount_pico_usd) "
            "FROM usage_time_buckets u JOIN pricing_usage_buckets p "
            "USING (source_id, bucket_epoch, model, service_tier, origin_node) "
            "WHERE u.origin_node = ? GROUP BY 1, 2 ORDER BY 1, 2",
            (int(window_start.timestamp()), f"import:{computer}"),
        ).fetchall()


async def test_import_and_removal_leave_the_account_estimate_and_local_ledger_intact(shared, monkeypatch):
    # Given an account with a nonzero estimate and a local request no account can claim.
    key = account_key("account")
    thread = "local-thread"
    write(shared.sessions / "local.jsonl",
          session(thread, shared.now - timedelta(hours=2)),
          served("attributed", shared.now - timedelta(hours=1), shared.first, thread=thread, tokens=123_000),
          served("unattributed", shared.now - timedelta(minutes=30), None, thread=thread, tokens=55_000))
    snapshot = await observe(shared.url, key, 25, shared.first)
    recorder = new_recorder(shared.url, shared.default)
    try:
        (before,) = await page(shared.url, recorder, key)
        assert (before["status"], before["priced_request_count"], before["unattributed_request_count"]) == (
            "estimated", 1, 1)
        assert Decimal(before["delta_usd"]) == Decimal("1.23")
        assert Decimal(before["estimated_total_usd"]) == Decimal("4.92")
        local_ledger = _ledger(shared.path)
        assert all(local_ledger.values())

        # When settled Codex and Claude amounts are imported across both periods.
        from aiteam.services.usage_transfer import export_usage, import_usage, remove_import

        window_start = shared.first - WEEK
        remote_url = f"sqlite+aiosqlite:///{shared.tmp / 'remote.db'}"
        await _seed_remote_buckets(remote_url, snapshot.observed_at, window_start)
        archive = shared.tmp / "remote.jsonl.gz"
        monkeypatch.setattr(node, "hardware_uuid", lambda: "remote-usage-test")
        await export_usage(remote_url, archive)
        imported = await import_usage(shared.url, archive, name="Remote computer")
        requests_per_harness = _BUCKETS_PER_WINDOW * _REQUESTS_PER_BUCKET
        assert imported.added_requests == 4 * requests_per_harness
        assert _import_totals(shared.path, imported.computer_id, window_start) == [
            (inside, harness, _BUCKETS_PER_WINDOW, requests_per_harness, _BUCKETS_PER_WINDOW * price)
            for inside in (0, 1)
            for harness, price in (("claude-code", _CLAUDE_PRICE_PER_BUCKET), ("codex", _PRICE_PER_BUCKET))
        ]

        # Then both the account page and the existing price and usage rows stay intact.
        assert await page(shared.url, recorder, key) == [before]
        assert _ledger(shared.path, local_buckets_only=True) == local_ledger

        await remove_import(shared.url, imported.computer_id)
        assert await page(shared.url, recorder, key) == [before]
        assert _ledger(shared.path) == local_ledger
    finally:
        await recorder.stop()
