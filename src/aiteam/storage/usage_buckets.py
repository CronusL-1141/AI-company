"""Writes of the time-bucketed usage ledger (docs/usage-overview-design.md §4.2-4.3).

A ledger, not a cache. Once the host deletes a Claude Code transcript, the rows it
gave are the only record of when that usage happened, so nothing here deletes or
zeroes a row. Every write compares and then writes the difference:

* a bucket whose facts are unchanged is left alone (its ``measured_at`` too), so a
  repeated or restarted measurement changes nothing;
* a changed bucket is overwritten, a new one inserted;
* a stored bucket the new measurement does not contain is kept as it is
  (``retained``): a source whose file is gone or shorter loses nothing.

Rows of one source carry its current project: when it changes, every row of the
source is relabelled.

Two writers:

* Claude Code: each measurement of an agent's transcript passes every bucket of
  that source (:meth:`UsageBucketStore.write_agent`, or
  :func:`write_source_buckets` inside the caller's transaction).
* Codex: the projection recomputes whole buckets ("windows") from this node's
  usage journal (``codex_usage_observations``). It reads the journal by recording
  position and commits that position (``usage_projection_cursors``) with the
  buckets it wrote, so every fact is projected even across a crash. Recomputing
  from the journal rather than adding to a bucket makes the realtime pass and the
  backfill (:meth:`UsageBucketStore.recompute_codex`) agree, whichever runs first
  or twice. Only this node's facts are projected (aiteam.storage.partition); the
  buckets of another node arrive by sync.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from typing import NamedTuple

from pydantic import ValidationError
from sqlalchemy import Row, Text, and_, func, insert, or_, select, type_coerce, update
from sqlalchemy.ext.asyncio import AsyncSession

from aiteam.clock import from_timestamp, utc_now
from aiteam.services.usage_buckets import CodexWindow, codex_counted_occurrences, codex_window_buckets
from aiteam.services.usage_coverage import LEADER_ROLE
from aiteam.storage.connection import begin_write, get_session
from aiteam.storage.models import (
    AgentModel,
    CodexUsageObservationModel,
    UsageProjectionCursorModel,
    UsageTimeBucketModel,
)
from aiteam.storage.partition import own
from aiteam.types import TOKEN_LAYERS, CodexUsageObservation, HarnessId, UsageBucket
from aiteam.usage_tally import USAGE_BUCKET_SECONDS, bucket_of

CODEX_CURSOR = "codex_ledger"
# Facts one realtime pass reads at most; a backlog drains over later passes.
CODEX_FACTS_PER_PASS = 2000
# Ids per IN (...) list.
_CHUNK = 400

_Obs = CodexUsageObservationModel
_Bucket = UsageTimeBucketModel
_FACTS = (*TOKEN_LAYERS, "requests")


class BucketWrite(NamedTuple):
    """What a write did (or, planned, would do) to the stored rows."""

    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    retained: int = 0  # stored, not in this measurement, kept as they are
    relabelled: int = 0  # rows whose project was rewritten

    def __add__(self, other: tuple) -> BucketWrite:  # type: ignore[override]
        return BucketWrite(*(a + b for a, b in zip(self, other, strict=True)))


@dataclass
class CodexRecompute:
    """One recompute of Codex windows: the write, and the facts left out by reason."""

    write: BucketWrite = field(default_factory=BucketWrite)
    windows: int = 0
    facts: int = 0
    skipped: Counter[str] = field(default_factory=Counter)
    unreadable: int = 0
    # (owner thread, bucket) pairs this recompute produced, for the backfill's report.
    buckets: list[tuple[str, UsageBucket]] = field(default_factory=list)


def _facts_of(row: Row | UsageBucket) -> tuple[int | None, ...]:
    return tuple(getattr(row, name) for name in _FACTS)


def _key_of(row: Row | UsageBucket) -> tuple[int, str, str]:
    return row.bucket_epoch, row.model, row.service_tier


async def write_source_buckets(
    session: AsyncSession,
    *,
    source_id: str,
    harness: HarnessId,
    project_id: str | None,
    buckets: Iterable[UsageBucket],
    epochs: Collection[int] | None = None,
    apply: bool = True,
    ledger_present: bool = True,
) -> BucketWrite:
    """Compare a source's buckets with its stored rows and write the difference.

    Runs in the caller's transaction, which must already hold the write lock when
    ``apply`` (``connection.begin_write``, or a write made before). ``epochs`` limits
    the comparison to those buckets (a Codex window); otherwise ``buckets`` is the
    source's whole measurement. With ``apply=False`` nothing is written and the
    result says what would have been; ``ledger_present=False`` plans against a
    database whose ledger table does not exist yet (every bucket would be new).
    """
    if not ledger_present:
        if apply:
            raise ValueError("cannot write a ledger whose table does not exist")
        return BucketWrite(inserted=sum(1 for _ in buckets))
    # Columns, not ORM objects: a long session has a thousand buckets, compared on every capture.
    query = select(
        _Bucket.bucket_epoch, _Bucket.model, _Bucket.service_tier, *(getattr(_Bucket, name) for name in _FACTS),
        _Bucket.harness,
    ).where(_Bucket.source_id == source_id)
    if epochs is not None:
        query = query.where(_Bucket.bucket_epoch.in_(list(epochs)))
    stored = {_key_of(row): row for row in (await session.execute(query)).all()}
    now = utc_now()
    inserts: list[dict] = []
    updated = unchanged = 0
    for bucket in buckets:
        row = stored.pop(_key_of(bucket), None)
        facts = dict(zip(_FACTS, _facts_of(bucket), strict=True))
        if row is None:
            inserts.append({
                "source_id": source_id, "bucket_epoch": bucket.bucket_epoch, "model": bucket.model,
                "service_tier": bucket.service_tier, **facts, "harness": harness.value,
                "project_id": project_id, "measured_at": now,
            })
            continue
        if _facts_of(row) == _facts_of(bucket) and row.harness == harness.value:
            unchanged += 1
            continue
        updated += 1
        if apply:
            await session.execute(update(_Bucket).where(
                _Bucket.source_id == source_id, _Bucket.bucket_epoch == bucket.bucket_epoch,
                _Bucket.model == bucket.model, _Bucket.service_tier == bucket.service_tier,
            ).values(**facts, harness=harness.value, measured_at=now))
    if inserts and apply:
        await session.execute(insert(_Bucket), inserts)
    relabel = (_Bucket.source_id == source_id) & _Bucket.project_id.is_distinct_from(project_id)
    if apply:
        relabelled = (await session.execute(update(_Bucket).where(relabel).values(project_id=project_id))).rowcount
    else:
        relabelled = int(await session.scalar(select(func.count()).select_from(_Bucket).where(relabel)) or 0)
    return BucketWrite(len(inserts), updated, unchanged, len(stored), relabelled or 0)


class UsageBucketStore:
    """The ledger's writers over one database."""

    def __init__(self, db_url: str) -> None:
        self._db_url = db_url

    async def write_agent(self, agent_id: str, *, harness: HarnessId, buckets: Iterable[UsageBucket]) -> BucketWrite:
        """Write an agents row's whole measurement (the row is the source) in a transaction of its own.

        The project is read from the row in the same transaction, so the buckets
        carry the project the row has now.
        """
        async with get_session(self._db_url) as session:
            await begin_write(session)
            project_id = await session.scalar(select(AgentModel.project_id).where(AgentModel.id == agent_id))
            return await write_source_buckets(
                session, source_id=agent_id, harness=harness, project_id=project_id, buckets=buckets,
            )

    # ------------------------------------------------------------ Codex projection

    async def start_codex_projection(self) -> int:
        """Begin realtime projection at the journal's current end, unless it has begun.

        Facts recorded before the first start are history: the backfill command
        projects them (a full projection is seconds of work, never done in the
        API). Returns the position the projection stands at.
        """
        async with get_session(self._db_url) as session:
            await begin_write(session)
            cursor = await session.get(UsageProjectionCursorModel, CODEX_CURSOR)
            if cursor is None:
                end = await session.scalar(select(func.coalesce(func.max(_Obs.seq), 0)).where(own(_Obs.origin_node)))
                cursor = UsageProjectionCursorModel(name=CODEX_CURSOR, seq=int(end or 0), updated_at=utc_now())
                session.add(cursor)
            return cursor.seq

    async def project_codex(self, *, limit: int = CODEX_FACTS_PER_PASS) -> CodexRecompute | None:
        """Project the facts recorded since the last pass; None before the projection has begun.

        The windows those facts fall in are recomputed whole, and the position
        advances in the same transaction.
        """
        async with get_session(self._db_url) as session:
            await begin_write(session)
            cursor = await session.get(UsageProjectionCursorModel, CODEX_CURSOR)
            if cursor is None:
                return None
            rows = (await session.execute(
                select(_Obs.seq, _Obs.occurred_at)
                .where(own(_Obs.origin_node), _Obs.kind == "ledger", _Obs.seq > cursor.seq)
                .order_by(_Obs.seq).limit(max(1, limit))
            )).all()
            if not rows:
                return CodexRecompute()
            windows = {bucket_of(at) for _, at in rows if at is not None}
            result = await _recompute_codex_windows(session, windows, apply=True, ledger_present=True)
            result.facts = len(rows)
            cursor.seq = int(rows[-1][0])
            cursor.updated_at = utc_now()
            return result

    async def codex_windows(self) -> list[int]:
        """Every window holding one of this node's response records, oldest first."""
        async with get_session(self._db_url) as session:
            moments = (await session.scalars(
                select(_Obs.occurred_at).where(
                    own(_Obs.origin_node), _Obs.kind == "ledger", _Obs.occurred_at.is_not(None),
                ),
            )).all()
        return sorted({bucket_of(at) for at in moments})

    async def recompute_codex(
        self, windows: Collection[int], *, apply: bool, ledger_present: bool = True,
    ) -> CodexRecompute:
        """Recompute these windows from the journal in one transaction (the backfill's unit)."""
        async with get_session(self._db_url) as session:
            if apply:
                await begin_write(session)
            return await _recompute_codex_windows(session, set(windows), apply=apply, ledger_present=ledger_present)


async def _recompute_codex_windows(
    session: AsyncSession, windows: set[int], *, apply: bool, ledger_present: bool,
) -> CodexRecompute:
    result = CodexRecompute(windows=len(windows))
    tallied = {window: await _tally_window(session, window, result) for window in sorted(windows)}
    owners = {owner for tally in tallied.values() for owner in tally.buckets}
    projects = await _codex_projects(session, await _codex_parents(session, owners))
    for window, tally in tallied.items():
        for owner, buckets in tally.buckets.items():
            result.write += await write_source_buckets(
                session, source_id=owner, harness=HarnessId.CODEX, project_id=projects.get(owner),
                buckets=buckets, epochs=(window,), apply=apply, ledger_present=ledger_present,
            )
            result.buckets += [(owner, bucket) for bucket in buckets]
    return result


async def _tally_window(session: AsyncSession, window: int, result: CodexRecompute) -> CodexWindow:
    """One window's response records by owner, counted against every occurrence of their responses."""
    start, end = from_timestamp(window), from_timestamp(window + USAGE_BUCKET_SECONDS)
    facts, unreadable = await _decoded(session, _ledger_rows(_Obs.occurred_at >= start, _Obs.occurred_at < end))
    result.unreadable += unreadable
    # Copies of these responses outside the window: usually none, so nothing to decode twice.
    occurrences = list(facts)
    responses = sorted({value.response_id for _, value in facts if value.response_id})
    for offset in range(0, len(responses), _CHUNK):
        found, _ = await _decoded(session, _ledger_rows(
            _Obs.response_id.in_(responses[offset:offset + _CHUNK]),
            or_(_Obs.occurred_at.is_(None), _Obs.occurred_at < start, _Obs.occurred_at >= end),
        ))
        occurrences += found
    parents = {value.parent_thread_id for _, value in occurrences if value.parent_thread_id}
    counted = codex_counted_occurrences(occurrences, await _ledger_sessions(session, parents))
    tally = codex_window_buckets(facts, counted)
    result.skipped.update(tally.skipped)
    return tally


def _ledger_rows(*conditions):
    """This node's response records meeting ``conditions``, as ``(seq, payload text)``."""
    return select(_Obs.seq, type_coerce(_Obs.payload, Text)).where(
        own(_Obs.origin_node), _Obs.kind == "ledger", *conditions,
    )


async def _decoded(session: AsyncSession, query) -> tuple[list[tuple[int, CodexUsageObservation]], int]:
    """``(seq, payload text)`` rows decoded off the event loop; returns the facts and the unreadable count."""
    rows = (await session.execute(query)).all()
    return await asyncio.to_thread(_decode, rows)


def _decode(rows: list) -> tuple[list[tuple[int, CodexUsageObservation]], int]:
    facts, unreadable = [], 0
    for seq, payload in rows:
        try:
            facts.append((int(seq), CodexUsageObservation.model_validate_json(payload)))
        except ValidationError:
            unreadable += 1
    return facts, unreadable


async def _ledger_sessions(session: AsyncSession, sessions: set[str]) -> set[str]:
    """The threads among ``sessions`` with at least one response record of this node."""
    found: set[str] = set()
    ordered = sorted(sessions)
    for offset in range(0, len(ordered), _CHUNK):
        found.update((await session.scalars(select(_Obs.session_id).distinct().where(
            own(_Obs.origin_node), _Obs.kind == "ledger", _Obs.session_id.in_(ordered[offset:offset + _CHUNK]),
        ))).all())
    return found


async def _codex_parents(session: AsyncSession, owners: Collection[str]) -> dict[str, str | None]:
    """Owner thread -> its parent thread, asked of every response record of the thread.

    A log names its thread's parent on the same session line that names the session,
    so a record carries both or, read after an unparsable line dropped the file's
    context, neither: there the parent is unknown, not absent. Asking the whole
    journal by session makes the answer the thread's own, the same in every pass
    whichever windows it recomputes together. Should records disagree, the least wins.
    """
    parent = func.json_extract(type_coerce(_Obs.payload, Text), "$.parent_thread_id")
    found: dict[str, str | None] = dict.fromkeys(owners)
    ordered = sorted(owners)
    for offset in range(0, len(ordered), _CHUNK):
        found.update((await session.execute(
            select(_Obs.session_id, func.min(parent))
            .where(own(_Obs.origin_node), _Obs.kind == "ledger",
                   _Obs.session_id.in_(ordered[offset:offset + _CHUNK]), parent.is_not(None))
            .group_by(_Obs.session_id)
        )).tuples().all())
    return found


async def _codex_projects(session: AsyncSession, parents: dict[str, str | None]) -> dict[str, str | None]:
    """Owner thread -> project of its agents row, else of its parent thread's row.

    A Codex leader row carries its thread as ``session_id``, a sub-agent row as
    ``cc_tool_use_id`` (hook_translator ``_capture_codex_usage``). Of several rows
    for one thread, the oldest with a project wins.
    """
    threads = sorted({*parents, *(parent for parent in parents.values() if parent)})
    by_thread: dict[str, str] = {}
    for offset in range(0, len(threads), _CHUNK):
        chunk = threads[offset:offset + _CHUNK]
        rows = (await session.execute(
            select(AgentModel.role, AgentModel.session_id, AgentModel.cc_tool_use_id, AgentModel.project_id)
            .where(
                AgentModel.harness == HarnessId.CODEX.value, AgentModel.project_id.is_not(None),
                or_(and_(AgentModel.role == LEADER_ROLE, AgentModel.session_id.in_(chunk)),
                    AgentModel.cc_tool_use_id.in_(chunk)),
            )
            .order_by(AgentModel.created_at)
        )).all()
        for role, session_id, tool_use_id, project_id in rows:
            thread = session_id if role == LEADER_ROLE else tool_use_id
            if thread:
                by_thread.setdefault(thread, project_id)
    return {owner: by_thread.get(owner) or by_thread.get(parent or "") for owner, parent in parents.items()}
