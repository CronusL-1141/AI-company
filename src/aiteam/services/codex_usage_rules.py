"""Which Codex usage-journal response records count, and where: one answer for usage and for amounts.

Two readers count the journal (``codex_usage_observations``): the time-bucketed usage
ledger (usage_buckets) and the charges (codex_usage_charges). Both take each response from
the same record (:func:`counted_records`) and file it under the same thread
(:func:`owner_thread`), so an amount always has its usage beside it. Nothing here reads or
writes the database.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta

from aiteam.services.codex_local_usage import CodexLocalUsageError, _Usage, _usage
from aiteam.types import CodexUsageObservation, CodexUsageTokens

# The provider whose usage the plan's quota windows meter.
PLAN_PROVIDER = "openai"
# The longest window a plan is known to have is a week; a day's room on top.
WINDOW_AT_MOST = timedelta(days=8)


def inherited_copy(value: CodexUsageObservation) -> bool:
    """A response of the parent thread, repeated in the log of a fork of it.

    Told by the thread the record itself names, not by whose log it is in: up to v1.18.2 a
    fork's log was read as its parent's from the repeated session line on, and the journal
    keeps those readings. Such a record names the fork, so it is the fork's own.
    """
    return value.thread_id is not None and value.thread_id == value.parent_thread_id


def own_response(value: CodexUsageObservation) -> bool:
    """A response written by the session it was made in: only such a record can give it an amount.

    A record that lost its session (after a line nobody could read) is its thread's own,
    as in the usage ledger. A child's record that names no thread cannot be told apart
    from its parent's replayed history, so it is not taken for the child's own.
    """
    if value.kind != "ledger" or value.response_id is None or value.occurred_at is None:
        return False
    return not inherited_copy(value) if value.thread_id is not None else not child_record(value)


def charged_response(value: CodexUsageObservation) -> bool:
    """Whether this record gives its response an amount: its own session's, from the plan's provider.

    Nothing else does. A reply of another provider that states a plan's window is priced
    for that plan's estimate alone (aiteam.storage.codex_usage_charges).
    """
    return own_response(value) and value.provider == PLAN_PROVIDER


def owner_thread(value: CodexUsageObservation) -> str | None:
    """The thread a record counts under: the one it names, else the session whose log it is in."""
    return value.thread_id or value.session_id


def charged_thread(value: CodexUsageObservation) -> str | None:
    """The thread a response's amount counts under, beside its usage; None where it gets no amount."""
    return owner_thread(value) if charged_response(value) else None


def child_record(value: CodexUsageObservation) -> bool:
    """A record of a child thread (it names a parent, or its session says it is a child)."""
    return bool(value.parent_thread_id) or value.session_child is True


def unanchored_child(value: CodexUsageObservation, ledger_sessions: set[str]) -> bool:
    """A child response without its owner thread cannot be told apart from replayed history."""
    return child_record(value) and value.thread_id is None and value.parent_thread_id not in ledger_sessions


def counted_records(
    records: Iterable[tuple[int, CodexUsageObservation]], ledger_sessions: set[str],
) -> dict[str, tuple[int, CodexUsageObservation]]:
    """Response id -> the one record it counts by, with that record's recording position.

    The earliest recorded that is neither an inherited copy nor an unanchored child's.
    ``records``: ``(seq, fact)`` from anywhere in the journal; ``ledger_sessions``: the
    threads with at least one response record.
    """
    counted: dict[str, tuple[int, CodexUsageObservation]] = {}
    for seq, value in records:
        if value.response_id is None or inherited_copy(value) or unanchored_child(value, ledger_sessions):
            continue
        if value.response_id not in counted or seq < counted[value.response_id][0]:
            counted[value.response_id] = (seq, value)
    return counted


def ledger_usage(tokens: CodexUsageTokens | None) -> _Usage | None:
    """A response record's counters, validated; None when absent or inconsistent."""
    if tokens is None:
        return None
    try:
        return _usage(tokens.model_dump(exclude_none=True), ledger=True)
    except CodexLocalUsageError:
        return None
