"""A token count after a response record is kept for its quota window only.

New Codex versions write each response twice: a ``token_usage_record`` with its own ID
and usage, then a cumulative ``token_count`` that also states the quota windows. Once a
file has written a record, its counts are not stored as usage again; a file that never
wrote one keeps them, as older versions' sessions need. What the user sees must not
move: the account page's amounts, the stored charges and the time-bucketed usage are
those the same logs gave before the change (``BEFORE``, taken from the code before it).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta

from aiteam.storage.usage_buckets import UsageBucketStore

from .._codex_plan import new_recorder, observe, page, quota, response, served, session, write
from .test_codex_usage_charges import FIRST, amounts

# Taken by running this test on the code before the change.
BEFORE = {'buckets': [('mixed', -18000, 'gpt-6-astra', 'default', 1000, 0, 0, 0, 1, 'codex'),
             ('mixed', -17100, 'gpt-6-astra', 'default', 3000, 0, 0, 0, 1, 'codex'),
             ('records', -11700, 'gpt-6-astra', 'default', 1500, 0, 0, 0, 1, 'codex')],
 'charges': {'m1': '0.01', 'm2': '0.03', 'r1': '0.015'},
 'page': {'account_key': 'a7937b64b8caa58f03721bb6bacf5c78cb235febe0e70b1b84cd99541461a08e',
          'assumed_tier_request_count': 0,
          'delta_usd': '0.04',
          'delta_used_percent': 50,
          'estimated_total_usd': '0.08',
          'interval_start': 'time',
          'limit_id': 'codex',
          'observed_at': 'time',
          'pending_bytes': None,
          'pending_file_count': None,
          'pending_request_count': None,
          'price_catalogs': [{'in_use_from': 'time',
                              'request_count': 2,
                              'version': 'only'}],
          'price_verification': [{'canonical_model': 'gpt-6-astra',
                                  'missing_price': False,
                                  'model': 'gpt-6-astra',
                                  'status': 'fresh',
                                  'verification': 'manual',
                                  'verified_at': 'time'}],
          'priced_request_count': 2,
          'pricing_mode': 'standard_equivalent',
          'reason_code': None,
          'requested_tier_request_count': 0,
          'resets_at': 'time',
          'source': 'codex_local_logs',
          'status': 'estimated',
          'unattributed_request_count': 3,
          'unpriced_models': [],
          'unpriced_request_count': 0,
          'used_percent': 50,
          'window_duration_ms': 604800000}}



def _anchor(shared) -> datetime:
    """A quarter hour before the test's now: the logs' times are minutes before it, one per bucket."""
    return shared.now - timedelta(seconds=shared.now.timestamp() % 900 + 900)


def _settled(value):
    """``value`` without what depends on when the test runs: times, snapshot IDs and the catalog's digest, which
    covers the date its prices were checked."""
    if isinstance(value, dict):
        return {key: _settled(item) for key, item in value.items()
                if not key.endswith("_snapshot_id") and key != "catalog_sha256"}
    if isinstance(value, list):
        return [_settled(item) for item in value]
    if isinstance(value, str):
        try:
            return "time" if datetime.fromisoformat(value).tzinfo is not None else value
        except ValueError:
            return value
    return value


def _logs(shared) -> None:
    ago = lambda minutes: _anchor(shared) - timedelta(minutes=minutes)  # noqa: E731
    # An older Codex version's count, then responses with their counts, then a count of its own.
    write(shared.sessions / "mixed.jsonl", session("mixed", ago(300)),
          quota(ago(299), shared.first, tokens=700),
          served("m1", ago(298), shared.first, thread="mixed", tokens=1000),
          served("m2", ago(283), shared.first, thread="mixed", tokens=3000),
          quota(ago(282), shared.first, tokens=500))
    # A session of an older version: counts only.
    write(shared.sessions / "old.jsonl", session("old", ago(260)),
          quota(ago(253), shared.first, tokens=2000), quota(ago(238), shared.first, tokens=4000))
    # Responses without counts.
    write(shared.sessions / "records.jsonl", session("records", ago(200)),
          response("r1", ago(193), thread="records", tokens=1500))


def _rows(shared, sql: str) -> list[tuple]:
    with sqlite3.connect(shared.path) as db:
        return db.execute(sql).fetchall()


async def _seen(shared, recorder) -> dict:
    await observe(shared.url, FIRST, 50, shared.first)
    (estimate,) = await page(shared.url, recorder, FIRST)
    store = UsageBucketStore(shared.url)
    await store.recompute_codex(await store.codex_windows(), apply=True)
    anchor = _anchor(shared)
    return {
        "page": _settled(estimate),
        "charges": {key: None if value is None else str(value) for key, value in amounts(shared).items()},
        "buckets": [(row[0], row[1] - int(anchor.timestamp()), *row[2:]) for row in _rows(shared, (
            "SELECT source_id, bucket_epoch, model, service_tier, input_tokens, output_tokens, "
            "cache_creation_tokens, cache_read_tokens, requests, harness FROM usage_time_buckets "
            "ORDER BY source_id, bucket_epoch, model"))],
    }


async def test_amounts_and_buckets_are_what_the_same_logs_gave_before(shared, clock, prices):
    prices("only", gpt_6_astra="10")
    _logs(shared)
    recorder = new_recorder(shared.url, shared.default)
    try:
        seen = await _seen(shared, recorder)
    finally:
        await recorder.stop()
    assert seen == BEFORE, json.dumps(seen, sort_keys=True)


async def test_counts_are_stored_as_usage_only_in_files_without_records(shared, clock, prices):
    prices("only", gpt_6_astra="10")
    _logs(shared)
    recorder = new_recorder(shared.url, shared.default)
    try:
        await recorder.run_once()
    finally:
        await recorder.stop()
    stored = _rows(shared, "SELECT json_extract(payload, '$.session_id'), kind, COUNT(*) "
                           "FROM codex_usage_observations GROUP BY 1, 2 ORDER BY 1, 2")
    # The mixed file's count before its first record stays; the three after it are not usage.
    assert stored == [("mixed", "ledger", 2), ("mixed", "legacy", 1), ("old", "legacy", 2), ("records", "ledger", 1)]
