"""Delivery verdict: one fact, three units, one rule (docs/user-notice-design.md §17).

Pure functions over rows already read; the ledger does the IO. Only a delivered
row (``confirmed_at``) fills a unit. A recent giving that is not delivered yet
only makes others wait (in flight). The asking session's own written row waits
for the prompt check: given again when the check finds it unseen, otherwise left
as it is in that session. Every "show it later" (after a failed write, after an
exit that did not paint it, after a start held back by the budget, in a new
context for a per-context entry) is this same verdict computed again at the next
fetch.

Evidence counts only for the giving it belongs to (§17.1): a giving is a row and
the instant it was given (``giving_id``), which the hook hands back in its receipt.

Nothing here names a catalog entry: the entry's attributes decide.
"""

from __future__ import annotations

import enum
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from aiteam.services.notices.catalog import KIND_RANK, SEVERITY_RANK, CatalogEntry
from aiteam.services.notices.waiting import snoozed
from aiteam.types import Notice, NoticeDelivery

INFLIGHT = timedelta(seconds=60)
# Item lines in one output (Codex shows one line); the summary line comes on top.
PER_OUTPUT = {"cc": 2, "codex": 1}
# Lines given per context, by the exit they were given at, and in all.
EVENT_BUDGET = {"SessionStart": 2, "UserPromptSubmit": 3}
CONTEXT_TOTAL = 5
TIMING = {"SessionStart": "session_start", "UserPromptSubmit": "prompt"}
# The render_at values the ledger pushes at; the others are local, immediate or listed only.
PUSHED = frozenset(TIMING.values())
# Delivery rows a hook rendered itself (imported local lines): never in a budget.
LOCAL_EVENT_PREFIX = "local:"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)


def giving_id(row_id: str, given_at: datetime) -> str:
    """The id a hook gets for one giving of a row, and returns in its receipt: "<row id>@<microseconds>"."""
    return f"{row_id}@{(given_at - _EPOCH) // _MICROSECOND}"


def parse_giving(text: str) -> tuple[str, datetime] | None:
    """(row id, given at) of a giving id; None for anything else (a bare row id carries no giving)."""
    row_id, sep, micros = text.rpartition("@")
    if not sep or not row_id or not (micros.isascii() and micros.isdigit()):
        return None
    try:
        return row_id, _EPOCH + int(micros) * _MICROSECOND
    except OverflowError:  # a receipt is hook input: not every digit string is a time
        return None


@dataclass(frozen=True)
class Ask:
    """The request being answered: which session, in which context, at which exit."""

    host: str
    session_id: str
    context_gen: str
    event: str
    source: str = ""
    scopes: frozenset[str] = frozenset({""})


@dataclass(frozen=True)
class Unit:
    """The delivery rows one key's decision reads (§17.2).

    ``session_id`` / ``context_gen`` None: rows of every session / context. A
    cool-down counts a delivery only after ``delivered_after``, or in the asking
    session (``own``): once per session, as it always was.
    """

    key: str
    host: str
    own: str
    session_id: str | None
    context_gen: str | None
    delivered_after: datetime | None = None

    def holds(self, row: NoticeDelivery) -> bool:
        return (row.key == self.key and row.host == self.host
                and (self.session_id is None or row.session_id == self.session_id)
                and (self.context_gen is None or row.context_gen == self.context_gen))

    def fills(self, row: NoticeDelivery) -> bool:
        """A delivered row of this unit (B fails)."""
        if row.confirmed_at is None:
            return False
        return (self.delivered_after is None or row.confirmed_at > self.delivered_after
                or row.session_id == self.own)

    def in_flight(self, row: NoticeDelivery, now: datetime) -> bool:
        """Given within the last minute, not delivered, and not the asker's own written row (C fails)."""
        if row.confirmed_at is not None or row.claimed_at <= now - INFLIGHT:
            return False
        return not (row.session_id == self.own and row.emitted_at is not None)


def unit_of(entry: CatalogEntry, key: str, ask: Ask, now: datetime) -> Unit:
    """The unit an entry's ``dedup`` selects for this request."""
    if entry.dedup == "per_context":
        return Unit(key, ask.host, ask.session_id, ask.session_id, ask.context_gen)
    if entry.dedup == "per_session":
        return Unit(key, ask.host, ask.session_id, ask.session_id, None)
    hours = entry.cooldown_hours
    window = now - timedelta(hours=hours) if hours is not None else None
    return Unit(key, ask.host, ask.session_id, None, None, window)


class Verdict(enum.StrEnum):
    """The judgement table's rows, first that holds (§17.4)."""

    AUDIENCE = "audience"
    DELIVERED = "delivered"
    IN_FLIGHT = "in_flight"
    WRITTEN = "written"
    TIMING = "timing"
    GIVE = "give"


def audience(entry: CatalogEntry, notice: Notice, ask: Ask, now: datetime) -> bool:
    """A: the row is open and meant for this session (host, project, session binding)."""
    if not entry.ledger or not entry.render_at & PUSHED or ask.host not in entry.hosts:
        return False
    if notice.host != ask.host and (notice.host or entry.per_host):
        # Bound to another host (its release command, reader or version). A
        # per_host row that names no host predates the binding: nobody's.
        return False
    if notice.project_id not in ask.scopes:
        return False
    if notice.session_id and notice.session_id != ask.session_id:
        return False
    return not snoozed(notice, now)


def timing_fits(entry: CatalogEntry, ask: Ask) -> bool:
    """The entry is said at this exit (and, at a session start, for this start source)."""
    if TIMING.get(ask.event) not in entry.render_at:
        return False
    if ask.event == "SessionStart":
        return entry.start_sources is None or ask.source in entry.start_sources
    return True


def own_row(unit: Unit, rows: Iterable[NoticeDelivery]) -> NoticeDelivery | None:
    """The asking session's latest row in the unit: the one a giving refreshes."""
    mine = [row for row in rows if unit.holds(row) and row.session_id == unit.own]
    return max(mine, key=lambda row: row.claimed_at) if mine else None


def verdict(entry: CatalogEntry, notice: Notice, ask: Ask, rows: Iterable[NoticeDelivery], *,
            carried: bool, unseen: Collection[str], now: datetime) -> Verdict:
    """Give this key at this exit, or why not.

    ``rows``: delivery rows of the key on this host. ``unseen``: ids of this
    session's written rows the prompt check found not shown (or could not check,
    at action level); its other written rows stay as they are in this session.
    """
    if not audience(entry, notice, ask, now):
        return Verdict.AUDIENCE
    unit = unit_of(entry, notice.key, ask, now)
    held = [row for row in rows if unit.holds(row)]
    if any(unit.fills(row) for row in held):
        return Verdict.DELIVERED
    if any(unit.in_flight(row, now) for row in held):
        return Verdict.IN_FLIGHT
    # This session's rows left here are undelivered and not in flight: written, or never written.
    own = [row for row in held if row.session_id == ask.session_id]
    if any(row.emitted_at is not None and row.id not in unseen for row in own):
        return Verdict.WRITTEN
    if not (timing_fits(entry, ask) or carried or own):
        return Verdict.TIMING
    return Verdict.GIVE


def budget_limits(ask: Ask) -> tuple[int, int]:
    """(lines given at this exit, lines given in all) a context may hold (§17.6)."""
    return EVENT_BUDGET.get(ask.event, 0), CONTEXT_TOTAL


def budget_left(own_rows: Iterable[NoticeDelivery], ask: Ask) -> int:
    """New lines this exit may still give in this context (§17.6); giving a row again is free.

    The give statement checks the same count inside its write
    (``StorageRepository.give_notice_delivery``): exits of one context race.
    """
    at_exit, in_all = budget_limits(ask)
    counted = [row for row in own_rows
               if row.context_gen == ask.context_gen and not row.event.startswith(LOCAL_EVENT_PREFIX)]
    at_this_exit = sum(1 for row in counted if row.event.split(":", 1)[0] == ask.event)
    return max(0, min(at_exit - at_this_exit, in_all - len(counted)))


def rank(entry: CatalogEntry, notice: Notice) -> tuple:
    """Severity first; an introduction (``yields``) after the news of its severity; then kind, age, key."""
    return (-SEVERITY_RANK[entry.severity], entry.yields, KIND_RANK[entry.kind], notice.first_seen_at, notice.key)
