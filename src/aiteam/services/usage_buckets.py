"""Rules that turn observed requests into time buckets (docs/usage-overview-design.md §4.3).

Reads and writes nothing; the writers are aiteam.storage.usage_buckets (and, for
Claude Code, the transcript parser that tallies while it sums).

* :func:`as_buckets` validates plain bucket rows (aiteam.usage_tally.BucketRow, the
  form they cross a process boundary in) into the shared type.
* :func:`codex_window_buckets` applies the usage journal's counting rules to the
  response records of one bucket window: a response counts once, by the record
  codex_usage_rules.counted_records picks, as its amount does. Every provider
  counts: this is usage, not a price.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field

from aiteam.services.codex_local_usage import usage_layers
from aiteam.services.codex_usage_rules import ledger_usage, owner_thread
from aiteam.types import TOKEN_LAYERS, CodexUsageObservation, PricingClaudeBucket, UsageBucket
from aiteam.usage_tally import BucketKey, BucketRow, BucketTally, Layers, PricedBucketRow, bucket_of


def as_buckets(rows: Iterable[BucketRow | PricedBucketRow]) -> list[UsageBucket]:
    """Plain bucket rows as validated buckets (raises ValidationError on a malformed row)."""
    return [
        UsageBucket(
            bucket_epoch=row[0], model=row[1], service_tier=row[2],
            **dict(zip(TOKEN_LAYERS, row[3:7], strict=True)), requests=row[7],
        )
        for row in rows
    ]


def as_claude_buckets(
    rows: Iterable[BucketRow | PricedBucketRow],
) -> tuple[list[UsageBucket], dict[BucketKey, PricingClaudeBucket]]:
    """Validate the two ledgers together, including rows received from the measurement child."""
    facts = list(rows)
    buckets = as_buckets(facts)
    prices = {}
    for row, bucket in zip(facts, buckets, strict=True):
        if len(row) == 8:  # A measurement made before prices were available.
            continue
        amount, priced = row[8:]
        price = PricingClaudeBucket(amount_pico_usd=amount, priced_requests=priced)
        key = (bucket.bucket_epoch, bucket.model, bucket.service_tier)
        if key in prices or price.priced_requests > bucket.requests:
            raise ValueError("inconsistent Claude usage and price rows")
        prices[key] = price
    return buckets, prices


@dataclass
class CodexWindow:
    """What one window's response records give: buckets by owner thread, and what was left out."""

    buckets: dict[str, list[UsageBucket]] = field(default_factory=dict)
    skipped: Counter[str] = field(default_factory=Counter)


def codex_layers(value: CodexUsageObservation) -> Layers | None:
    """A response record's four layers; None when its counters are absent or inconsistent."""
    usage = ledger_usage(value.usage)
    if usage is None:
        return None
    layers = usage_layers(usage.values)
    if layers["input_tokens"] < 0:  # cached and cache-write input together exceed the input
        return None
    return tuple(layers[name] for name in TOKEN_LAYERS)  # type: ignore[return-value]


def codex_window_buckets(
    facts: Iterable[tuple[int, CodexUsageObservation]], counted: Collection[int],
) -> CodexWindow:
    """Tally response records (``(seq, fact)``) by owner thread; ``counted``: the seqs of those that count.

    Such a record is tallied when it has a time, valid counters and an owner thread.
    """
    window = CodexWindow()
    tallies: dict[str, BucketTally] = {}
    for seq, value in facts:
        if value.kind != "ledger":
            continue
        reason = _skip_reason(seq, value, counted)
        layers = None if reason else codex_layers(value)
        if layers is None:
            window.skipped[reason or "invalid_usage"] += 1
            continue
        owner = owner_thread(value) or ""
        key = (bucket_of(value.occurred_at), value.model or "", value.service_tier or "")  # type: ignore[arg-type]
        tallies.setdefault(owner, BucketTally()).count(key, layers)
    window.buckets = {owner: as_buckets(tally.rows()) for owner, tally in tallies.items()}
    return window


def _skip_reason(seq: int, value: CodexUsageObservation, counted: Collection[int]) -> str:
    if value.response_id is None:
        return "missing_response_id"
    if value.occurred_at is None:
        return "missing_time"
    if seq not in counted:
        # An inherited copy, an unanchored child record, or a later copy of a
        # response already counted.
        return "not_counted_occurrence"
    if not owner_thread(value):
        return "missing_owner"
    return ""
