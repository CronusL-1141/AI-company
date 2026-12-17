"""Bucket arithmetic of the time-bucketed usage ledger (docs/usage-overview-design.md §4).

The ledger (``usage_time_buckets``) keeps one source's ``usage_sum`` per 15-minute UTC
bucket, observed model and service tier. Here: which bucket an instant falls in, and
the running tally a writer keeps while it reads a source's requests.

A leaf module (standard library and aiteam.clock only): the transcript parser runs it
in the re-measure child process, which imports nothing it does not need, and
aiteam.types takes the bucket width from here.

**A request is placed by the first line that names it.** A streamed reply writes
several lines under one request id, each later one replacing the earlier snapshot.
Its bucket, model and tier are fixed when it is first seen and only its numbers
change afterwards, so a later parse of a longer file never moves usage out of a
bucket an earlier parse wrote. That is what lets the writers compare and overwrite
without ever deleting a row: the buckets a growing transcript yields only grow.
"""

from __future__ import annotations

from datetime import datetime

from aiteam.clock import parse_utc

# 15 minutes, not an hour: local hours of zones with a half- or quarter-hour offset
# start on a quarter hour of UTC.
USAGE_BUCKET_SECONDS = 900

# (bucket_epoch, model, service_tier): a bucket within one source.
BucketKey = tuple[int, str, str]
# The four layers in types.TOKEN_LAYERS order: input, output, cache creation, cache read.
Layers = tuple[int, int, int, int]
# One bucket as plain values: key, the four layers, then the request count. The form a
# bucket crosses a process boundary in; aiteam.services.usage_buckets validates it.
BucketRow = tuple[int, str, str, int, int, int, int, int]
# The same facts followed by the priced subtotal (pico USD) and its request count.
PricedBucketRow = tuple[*BucketRow, int | None, int]


def bucket_epoch(seconds: float) -> int:
    """The UTC epoch second of the bucket holding the instant ``seconds``."""
    return int(seconds // USAGE_BUCKET_SECONDS) * USAGE_BUCKET_SECONDS


def bucket_of(moment: datetime) -> int:
    """The bucket holding an aware instant."""
    return bucket_epoch(moment.timestamp())


def bucket_of_text(raw: object) -> int | None:
    """The bucket of an ISO-8601 timestamp (transcript lines carry one), None if unreadable."""
    if not isinstance(raw, str):
        return None
    moment = parse_utc(raw)
    return None if moment is None else bucket_of(moment)


class BucketTally:
    """Per-bucket layers and request counts of one source, kept as its requests arrive.

    :meth:`count` adds a request; :meth:`replace` swaps the snapshot of one already
    counted (a streamed reply's later line) and leaves the request count alone.
    """

    __slots__ = ("_cells",)

    def __init__(self) -> None:
        # key -> [the four layers..., requests]
        self._cells: dict[BucketKey, list[int]] = {}

    def count(self, key: BucketKey, layers: Layers) -> None:
        cell = self._cells.setdefault(key, [0, 0, 0, 0, 0])
        for i, value in enumerate(layers):
            cell[i] += value
        cell[4] += 1

    def replace(self, key: BucketKey, old: Layers, new: Layers) -> None:
        cell = self._cells[key]
        for i, (before, after) in enumerate(zip(old, new, strict=True)):
            cell[i] += after - before

    def rows(self) -> list[BucketRow]:
        """Every bucket, in key order."""
        return [(*key, *cell) for key, cell in sorted(self._cells.items())]  # type: ignore[misc]


class TranscriptTally(BucketTally):
    """Incremental Claude amounts beside the token counts, with no per-request ledger on disk."""

    __slots__ = ("_prices",)

    def __init__(self) -> None:
        super().__init__()
        self._prices: dict[BucketKey, tuple[int, int]] = {}

    def revise_amount(self, key: BucketKey, old: int | None, new: int | None) -> None:
        if old == new:
            return
        subtotal, priced = self._prices.get(key, (0, 0))
        self._prices[key] = (subtotal + (new or 0) - (old or 0), priced + (new is not None) - (old is not None))

    def priced_rows(self) -> list[PricedBucketRow]:
        """Keep a measured zero distinct from a quarter with no price."""
        result = []
        for key, layers in sorted(self._cells.items()):
            subtotal, priced = self._prices.get(key, (0, 0))
            result.append((*key, *layers, subtotal if priced else None, priced))
        return result
