"""Rules that turn observed requests into time buckets (docs/usage-overview-design.md §4.3).

Reads and writes nothing; the writers are aiteam.storage.usage_buckets (and, for
Claude Code, the transcript parser that tallies while it sums).

* :func:`as_buckets` validates plain bucket rows (aiteam.usage_tally.BucketRow, the
  form they cross a process boundary in) into the shared type.
* :func:`codex_window_buckets` applies the usage journal's counting rules to the
  response records of one bucket window: a response counts once, by its earliest
  recorded occurrence; a copy under another owner thread (a fork's replayed history)
  never counts, nor does a child's record that cannot be told apart from replay
  (codex_usage_rules, shared with the plan prediction). Unlike the prediction,
  every provider counts: this is usage, not a price.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field

from aiteam.services.codex_local_usage import usage_layers
from aiteam.services.codex_usage_rules import inherited_copy, ledger_usage, unanchored_child
from aiteam.types import TOKEN_LAYERS, CodexUsageObservation, UsageBucket
from aiteam.usage_tally import BucketRow, BucketTally, Layers, bucket_of


def as_buckets(rows: Iterable[BucketRow]) -> list[UsageBucket]:
    """Plain bucket rows as validated buckets (raises ValidationError on a malformed row)."""
    return [
        UsageBucket(
            bucket_epoch=row[0], model=row[1], service_tier=row[2],
            **dict(zip(TOKEN_LAYERS, row[3:7], strict=True)), requests=row[7],
        )
        for row in rows
    ]


@dataclass
class CodexWindow:
    """What one window's response records give: buckets by owner thread, and what was left out."""

    buckets: dict[str, list[UsageBucket]] = field(default_factory=dict)
    # Owner thread -> its parent thread, to resolve a project through the parent.
    parents: dict[str, str | None] = field(default_factory=dict)
    skipped: Counter[str] = field(default_factory=Counter)


def codex_counted_occurrences(
    occurrences: Iterable[tuple[int, CodexUsageObservation]], ledger_sessions: set[str],
) -> dict[str, int]:
    """Response id -> recording position (seq) of the occurrence that counts.

    The earliest recorded occurrence that is neither an inherited copy nor an
    unanchored child record. ``occurrences`` are response records from anywhere in
    the journal; ``ledger_sessions`` the threads with at least one response record.
    """
    counted: dict[str, int] = {}
    for seq, value in occurrences:
        if value.response_id is None or inherited_copy(value) or unanchored_child(value, ledger_sessions):
            continue
        if seq < counted.get(value.response_id, seq + 1):
            counted[value.response_id] = seq
    return counted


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
    facts: Iterable[tuple[int, CodexUsageObservation]], counted: dict[str, int],
) -> CodexWindow:
    """Tally response records (``(seq, fact)``) by owner thread; ``counted`` from :func:`codex_counted_occurrences`.

    A record counts when it is the counted occurrence of its response, has a time and
    valid counters, and names its owner thread (the session, else the thread).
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
        owner = value.session_id or value.thread_id or ""
        key = (bucket_of(value.occurred_at), value.model or "", value.service_tier or "")  # type: ignore[arg-type]
        tallies.setdefault(owner, BucketTally()).count(key, layers)
        window.parents.setdefault(owner, value.parent_thread_id)
    window.buckets = {owner: as_buckets(tally.rows()) for owner, tally in tallies.items()}
    return window


def _skip_reason(seq: int, value: CodexUsageObservation, counted: dict[str, int]) -> str:
    if value.response_id is None:
        return "missing_response_id"
    if value.occurred_at is None:
        return "missing_time"
    if counted.get(value.response_id) != seq:
        # An inherited copy, an unanchored child record, or a later copy of a
        # response already counted.
        return "not_counted_occurrence"
    if not (value.session_id or value.thread_id):
        return "missing_owner"
    return ""
