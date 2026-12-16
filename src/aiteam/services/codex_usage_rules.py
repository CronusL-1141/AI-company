"""Which Codex usage-journal response records count: the predicates every projection shares.

Two readers count the journal (``codex_usage_observations``): the plan usage, which
charges each response once (codex_usage_charges), and the time-bucketed usage ledger
(usage_buckets). Nothing here reads or writes the database.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta

from aiteam.services.codex_local_usage import CodexLocalUsageError, _Usage, _usage
from aiteam.types import CodexUsageObservation, CodexUsageTokens, CodexUsageWindow

# The provider whose usage the plan's quota windows meter.
PLAN_PROVIDER = "openai"
# The longest window a plan is known to have is a week; a day's room on top.
WINDOW_AT_MOST = timedelta(days=8)


def may_still_count(occurred_at: datetime, now: datetime, windows: Iterable[CodexUsageWindow] = ()) -> bool:
    """Whether a response can count in a quota window still open, so that it is worth charging.

    Reading years of history for the first time would otherwise price all of it, for
    windows no estimate is asked about any more.
    """
    return occurred_at > now - WINDOW_AT_MOST or any(window.resets_at > now for window in windows)


def inherited_copy(value: CodexUsageObservation) -> bool:
    """A response record copied into another thread's log (a fork's replayed history)."""
    return bool(value.thread_id and value.session_id and value.thread_id != value.session_id)


def own_response(value: CodexUsageObservation) -> bool:
    """A response written by the session it was made in: the one record its charge rests on.

    A child's record that names no thread cannot be told apart from its parent's
    replayed history, so it is not taken for the child's own.
    """
    if value.kind != "ledger" or value.response_id is None or value.occurred_at is None:
        return False
    return value.thread_id == value.session_id if value.thread_id is not None else value.session_child is not True


def child_record(value: CodexUsageObservation) -> bool:
    """A record of a child thread (it names a parent, or its session says it is a child)."""
    return bool(value.parent_thread_id) or value.session_child is True


def unanchored_child(value: CodexUsageObservation, ledger_sessions: set[str]) -> bool:
    """A child response without its owner thread cannot be told apart from replayed history."""
    return child_record(value) and value.thread_id is None and value.parent_thread_id not in ledger_sessions


def ledger_usage(tokens: CodexUsageTokens | None) -> _Usage | None:
    """A response record's counters, validated; None when absent or inconsistent."""
    if tokens is None:
        return None
    try:
        return _usage(tokens.model_dump(exclude_none=True), ledger=True)
    except CodexLocalUsageError:
        return None
