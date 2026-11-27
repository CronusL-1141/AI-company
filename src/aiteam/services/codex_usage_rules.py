"""Which Codex usage-journal response records count: the predicates every projection shares.

Two projections read the journal (``codex_usage_observations``): the plan prediction
(codex_usage_projection) and the time-bucketed usage ledger (usage_buckets). Both
apply these rules; neither reads or writes the database here.
"""

from __future__ import annotations

from aiteam.services.codex_local_usage import CodexLocalUsageError, _Usage, _usage
from aiteam.types import CodexUsageObservation, CodexUsageTokens


def inherited_copy(value: CodexUsageObservation) -> bool:
    """A response record copied into another thread's log (a fork's replayed history)."""
    return bool(value.thread_id and value.session_id and value.thread_id != value.session_id)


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
