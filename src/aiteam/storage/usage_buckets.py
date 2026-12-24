"""Writes of the time-bucketed usage ledger (docs/usage-overview-design.md §4.2-4.3).

Once the host deletes a Claude Code transcript, its measured rows are the only
record of when that usage happened. They are never deleted or zeroed here.
Every write compares and then writes the difference:

* a bucket whose facts are unchanged is left alone (its ``measured_at`` too), so a
  repeated or restarted measurement changes nothing;
* a changed bucket is overwritten, a new one inserted;
* a stored bucket the new measurement does not contain is kept as it is
  (``retained``): a source whose file is gone or shorter loses nothing.

This node's measured rows carry the source's current project. A measurement
replaces imported rows of the same source and quarter hour in both ledgers.

Two writers:

* Claude Code: each measurement of an agent's transcript passes every bucket of
  that source (:meth:`UsageBucketStore.write_agent`, or
  :func:`write_source_buckets` inside the caller's transaction).
* Codex: the projection recomputes whole buckets ("windows") from this node's
  usage journal (``codex_usage_observations``). It reads the journal by recording
  position and commits that position (``usage_projection_cursors``) with the
  buckets it wrote, so every fact is projected even across a crash. Everything is
  read and tallied from one snapshot, before the write lock is taken. With the lock
  held, the tally is made again if any fact was recorded since, in whichever window:
  a fact can tell whose child a thread is, or that a response of another window
  counts. What is written is therefore what the whole journal gives at that moment,
  in a number of statements that does not grow with the threads. Recomputing from the
  journal rather than adding to a bucket makes the realtime pass and the backfill
  (:meth:`UsageBucketStore.recompute_codex`) agree, whichever runs first or twice.
  Only this node's facts are projected (aiteam.storage.partition); the buckets of
  another node arrive by sync.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import NamedTuple

from sqlalchemy import ColumnElement, Row, and_, bindparam, func, insert, or_, select, tuple_, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncSession

from aiteam.backports import batched
from aiteam.clock import from_timestamp, utc_now
from aiteam.services.usage_buckets import codex_window_buckets
from aiteam.services.usage_coverage import LEADER_ROLE
from aiteam.storage.claude_usage_amounts import ClaudeAmountCell, stored_claude_amounts, write_claude_amounts
from aiteam.storage.codex_usage_facts import counted_here, decoded, id_chunks, ledger_rows
from aiteam.storage.connection import begin_write, get_session
from aiteam.storage.models import (
    AgentModel,
    CodexUsageObservationModel,
    UsageProjectionCursorModel,
    UsageTimeBucketModel,
)
from aiteam.storage.partition import Origins, imported, measured_origins, own, within
from aiteam.storage.usage_displacement import claude_aliases, displace_imports, portable_claude_source
from aiteam.storage.usage_series import snapshot
from aiteam.sync import context as sync_context
from aiteam.types import TOKEN_LAYERS, HarnessId, PricingClaudeBucket, UsageBucket
from aiteam.usage_tally import USAGE_BUCKET_SECONDS, BucketKey, bucket_of

CODEX_CURSOR = "codex_ledger"
# Facts one realtime pass reads at most; a backlog drains over later passes.
CODEX_FACTS_PER_PASS = 2000

_Obs = CodexUsageObservationModel
_Bucket = UsageTimeBucketModel
_Cursor = UsageProjectionCursorModel
_FACTS = (*TOKEN_LAYERS, "requests")
# Quarter hours of a thread per IN (...) list.
_QUARTERS_AT_ONCE = 400


class BucketWrite(NamedTuple):
    """What a write did (or, planned, would do) to the stored rows."""

    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    retained: int = 0  # stored, not in this measurement, kept as they are
    relabelled: int = 0  # rows whose project was rewritten

    def __add__(self, other: tuple) -> BucketWrite:  # type: ignore[override]
        return BucketWrite(*(a + b for a, b in zip(self, other, strict=True)))


class ClaudeBucketBackfill(NamedTuple):
    """Usage, amounts and remaining gaps for a transcript compared with its local ledger."""

    write: BucketWrite = BucketWrite()
    prices_inserted: int = 0
    prices_filled: int = 0
    usage_mismatches: int = 0
    added_requests: int = 0
    newly_priced: int = 0
    mismatched_requests: int = 0
    matching_unpriced_requests: int = 0

    def __add__(self, other: tuple) -> ClaudeBucketBackfill:  # type: ignore[override]
        return ClaudeBucketBackfill(*(a + b for a, b in zip(self, other, strict=True)))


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


def _key_of(row: Row | UsageBucket) -> BucketKey:
    return row.bucket_epoch, row.model, row.service_tier


async def _stored_rows(session: AsyncSession, condition: ColumnElement[bool]) -> Sequence[Row]:
    # Columns, not ORM objects: a long session has a thousand buckets, compared on every capture.
    return (await session.execute(select(
        _Bucket.source_id, _Bucket.bucket_epoch, _Bucket.model, _Bucket.service_tier,
        *(getattr(_Bucket, name) for name in _FACTS), _Bucket.harness, _Bucket.origin_node,
    ).where(condition, ~imported(_Bucket.origin_node)))).all()


async def _stored_buckets(session: AsyncSession, source_id: str) -> dict[BucketKey, Row]:
    return {_key_of(row): row for row in await _stored_rows(session, _Bucket.source_id == source_id)}


def _usage_values(
    source_id: str, harness: HarnessId, project_id: str | None, bucket: UsageBucket, now: datetime,
) -> dict:
    return dict(
        source_id=source_id, bucket_epoch=bucket.bucket_epoch, model=bucket.model,
        service_tier=bucket.service_tier, harness=harness.value, project_id=project_id, measured_at=now,
        **dict(zip(_FACTS, _facts_of(bucket), strict=True)),
    )


def _append_price(
    cells: list[ClaudeAmountCell], pricing: Mapping[BucketKey, PricingClaudeBucket] | None,
    bucket: UsageBucket, row: Row | None, *, replace: bool = False,
) -> None:
    if not pricing:
        return
    key = _key_of(bucket)
    quote = pricing.get(key)
    if quote is None:
        return
    if quote.priced_requests > bucket.requests:
        raise ValueError("priced requests exceed measured usage requests")
    origin = row.origin_node if row is not None else sync_context.current_origin()
    cells.append(ClaudeAmountCell(key, origin, quote, replace))


async def write_source_buckets(
    session: AsyncSession,
    *,
    source_id: str,
    harness: HarnessId,
    project_id: str | None,
    buckets: Iterable[UsageBucket],
    pricing: Mapping[BucketKey, PricingClaudeBucket] | None = None,
) -> BucketWrite:
    """Compare a source's whole measurement with its stored rows and write the difference.

    Runs in the caller's transaction, which must already hold the write lock
    (``connection.begin_write``, or a write made before).
    Claude Code amounts share the transaction with their usage. An unchanged
    cell can gain an amount, and retains any amount already settled.
    """
    buckets = list(buckets)
    if buckets:
        conn = await session.connection()
        await conn.run_sync(_displace_measured, source_id, harness, {bucket.bucket_epoch for bucket in buckets})
    stored = await _stored_buckets(session, source_id)
    is_claude = harness == HarnessId.CLAUDE_CODE
    claude_origins = measured_origins() if is_claude else None
    now = utc_now()
    inserts: list[dict] = []
    amounts: list[ClaudeAmountCell] = []
    updated = unchanged = retained = 0
    for bucket in buckets:
        row = stored.pop(_key_of(bucket), None)
        if row is not None and claude_origins is not None and row.origin_node not in claude_origins:
            retained += 1
            continue
        same_facts = row is not None and _facts_of(row) == _facts_of(bucket)
        if is_claude:
            _append_price(amounts, pricing, bucket, row, replace=row is not None and not same_facts)
        if row is None:
            inserts.append(_usage_values(source_id, harness, project_id, bucket, now))
            continue
        if same_facts and row.harness == harness.value:
            unchanged += 1
            continue
        updated += 1
        facts = dict(zip(_FACTS, _facts_of(bucket), strict=True))
        await session.execute(update(_Bucket).where(
            _Bucket.source_id == source_id, _Bucket.bucket_epoch == bucket.bucket_epoch,
            _Bucket.model == bucket.model, _Bucket.service_tier == bucket.service_tier,
        ).values(**facts, harness=harness.value, measured_at=now))
    if inserts:
        await session.execute(insert(_Bucket), inserts)
    if amounts:
        await write_claude_amounts(
            session, source_id, amounts, await stored_claude_amounts(session, source_id), apply=True,
        )
    origins = claude_origins if is_claude else sync_context.own_origins()
    relabelled = await _relabel(session, {source_id: project_id}, origins=origins)
    return BucketWrite(len(inserts), updated, unchanged, retained + len(stored), relabelled)


def _unpriced(requests: int, price: Row | None) -> int:
    if price is None:
        return requests
    return max(0, requests - price.priced_requests)


async def confirmed_claude_buckets(
    session: AsyncSession, source_id: str,
    measurements: Iterable[tuple[list[UsageBucket], dict[BucketKey, PricingClaudeBucket]]],
) -> tuple[list[UsageBucket], dict[BucketKey, PricingClaudeBucket]]:
    """A filename match authorizes only the prices of matching, locally measured cells."""
    stored = await _stored_buckets(session, source_id)
    origins = measured_origins()
    confirmed = []
    pricing = {}
    for buckets, quotes in measurements:
        for bucket in buckets:
            key = _key_of(bucket)
            row = stored.get(key)
            if row is None or row.harness != HarnessId.CLAUDE_CODE.value or row.origin_node not in origins:
                continue
            if _facts_of(row) == _facts_of(bucket):
                confirmed.append(bucket)
                if key in quotes:
                    pricing[key] = quotes[key]
                del stored[key]
    return confirmed, pricing


async def backfill_claude_source_buckets(
    session: AsyncSession,
    *,
    source_id: str,
    project_id: str | None,
    buckets: Iterable[UsageBucket],
    pricing: Mapping[BucketKey, PricingClaudeBucket] | None = None,
    apply: bool = True,
    ledger_present: bool = True,
    amounts_present: bool = True,
) -> ClaudeBucketBackfill:
    """Backfill this node's transcript with the caller's write lock when applying.

    An existing measured usage row can gain a price when its facts match. The
    original row stays as measured. A new cell takes precedence over an import.
    """
    if apply and not (ledger_present and amounts_present):
        raise ValueError("cannot write a ledger whose tables do not exist")
    stored = await _stored_buckets(session, source_id) if ledger_present else {}
    prices = await stored_claude_amounts(session, source_id) if ledger_present and amounts_present else {}
    origins = measured_origins()
    harness = HarnessId.CLAUDE_CODE
    now = utc_now()
    inserts: list[dict] = []
    amounts: list[ClaudeAmountCell] = []
    mismatches: list[Row] = []
    epochs: set[int] = set()
    unchanged = retained = matching_unpriced = existing_prices_for_new_usage = 0
    for bucket in buckets:
        key = _key_of(bucket)
        row = stored.pop(key, None)
        if row is None:
            inserts.append(_usage_values(source_id, harness, project_id, bucket, now))
            unpriced = _unpriced(bucket.requests, prices.get(key))
            # Sync may deliver the matching amount before its usage row. It now has measured usage to count against.
            existing_prices_for_new_usage += bucket.requests - unpriced
        else:
            if row.origin_node not in origins or row.harness != harness.value:
                retained += 1
                continue
            if _facts_of(row) != _facts_of(bucket):
                mismatches.append(row)
                retained += 1
                continue
            unchanged += 1
            unpriced = _unpriced(row.requests, prices.get(key))
        matching_unpriced += unpriced
        epochs.add(bucket.bucket_epoch)
        _append_price(amounts, pricing, bucket, row)
    mismatches.extend(row for row in stored.values() if row.origin_node in origins and row.harness == harness.value)
    if apply and epochs:
        conn = await session.connection()
        await conn.run_sync(_displace_measured, source_id, harness, epochs)
        if inserts:
            await session.execute(insert(_Bucket), inserts)
    costs = await write_claude_amounts(session, source_id, amounts, prices, apply=apply)
    return ClaudeBucketBackfill(
        write=BucketWrite(inserted=len(inserts), unchanged=unchanged, retained=retained + len(stored)),
        prices_inserted=costs.inserted, prices_filled=costs.filled, usage_mismatches=len(mismatches),
        added_requests=sum(values["requests"] for values in inserts),
        newly_priced=costs.newly_priced + existing_prices_for_new_usage,
        mismatched_requests=sum(_unpriced(row.requests, prices.get(_key_of(row))) for row in mismatches),
        matching_unpriced_requests=matching_unpriced - costs.newly_priced,
    )


def _displace_measured(conn: Connection, source_id: str, harness: HarnessId, epochs: set[int]) -> None:
    sources = {source_id}
    if harness == HarnessId.CLAUDE_CODE:
        sources = claude_aliases(conn, source_id, portable_claude_source(conn, source_id))
    displace_imports(conn, ((source, epoch) for source in sources for epoch in epochs))


async def _relabel(
    session: AsyncSession, projects: Mapping[str, str | None], *, origins: Origins, apply: bool = True,
) -> int:
    """Give this node's measurements of these sources their current project; the number of rows that had another."""
    if not projects:
        return 0
    table = _Bucket.__table__
    others = and_(table.c.source_id == bindparam("source"), within(table.c.origin_node, origins),
                  ~imported(table.c.origin_node), table.c.project_id.is_distinct_from(bindparam("project")))
    sources = [{"source": source, "project": project} for source, project in projects.items()]
    conn = await session.connection()
    if apply:
        relabel = update(table).where(others).values(project_id=bindparam("project"))
        return (await conn.execute(relabel, sources)).rowcount
    count = select(func.count()).select_from(table).where(others)
    return sum([int(await conn.scalar(count, source) or 0) for source in sources])


class UsageBucketStore:
    """The ledger's writers over one database."""

    def __init__(self, db_url: str) -> None:
        self._db_url = db_url

    async def write_agent(
        self, agent_id: str, *, harness: HarnessId, buckets: Iterable[UsageBucket],
        pricing: Mapping[BucketKey, PricingClaudeBucket] | None = None,
    ) -> BucketWrite:
        """Write an agents row's whole measurement (the row is the source) in a transaction of its own.

        The project is read from the row in the same transaction, so the buckets
        carry the project the row has now.
        """
        async with get_session(self._db_url) as session:
            await begin_write(session)
            project_id = await session.scalar(select(AgentModel.project_id).where(AgentModel.id == agent_id))
            return await write_source_buckets(
                session, source_id=agent_id, harness=harness, project_id=project_id, buckets=buckets,
                pricing=pricing,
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
            cursor = await session.get(_Cursor, CODEX_CURSOR)
            if cursor is None:
                cursor = _Cursor(name=CODEX_CURSOR, seq=await _journal_end(session), updated_at=utc_now())
                session.add(cursor)
            return cursor.seq

    async def project_codex(self, *, limit: int = CODEX_FACTS_PER_PASS) -> CodexRecompute | None:
        """Project the facts recorded since the last pass; None before the projection has begun.

        The windows those facts fall in are recomputed whole, and the position
        advances in the transaction that writes them.
        """
        async with snapshot(self._db_url) as session:
            position = await _position(session)
            if position is None:
                return None
            reached, tally = await _tally_after(session, position, limit)
        if reached == position:
            return tally.result
        async with get_session(self._db_url) as session:
            await begin_write(session)
            if await _grown(session, tally.journal_end) or not await _advance(session, position, reached):
                position = await _position(session)
                reached, tally = await _tally_after(session, position, limit)
                await _advance(session, position, reached)
            await _write_codex(session, tally, apply=True, ledger_present=True, labelled=set())
        return tally.result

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
        labelled: set[str] | None = None,
    ) -> CodexRecompute:
        """Recompute these windows from the journal in one transaction (the backfill's unit).

        ``labelled``: the threads whose rows earlier transactions of the run gave their
        project, added to here. A thread's rows are all labelled with its first window; a
        preview, which writes nothing, would count them again with each one.
        """
        async with snapshot(self._db_url) as session:
            tally = await _tally_codex(session, windows)
        async with get_session(self._db_url) as session:
            if apply:
                await begin_write(session)
            if await _grown(session, tally.journal_end):
                tally = await _tally_codex(session, windows)
            await _write_codex(session, tally, apply=apply, ledger_present=ledger_present,
                               labelled=set() if labelled is None else labelled)
        return tally.result


class _CodexTally(NamedTuple):
    """Codex windows as the journal gave them at one moment, still to be written."""

    journal_end: int
    parents: dict[str, str | None]  # every thread in the result -> its parent
    result: CodexRecompute


async def _journal_end(session: AsyncSession) -> int:
    """The last position given in the journal, whichever node's fact it went to.

    Asked for this node's last one, a center whose edges alone have worked for a while
    would read back through all they sent.
    """
    return await session.scalar(select(func.max(_Obs.seq))) or 0


async def _grown(session: AsyncSession, end: int) -> bool:
    """Whether this node recorded a fact since the journal ended there. Facts never change: if not, nor did a tally."""
    return await session.scalar(select(_Obs.seq).where(own(_Obs.origin_node), _Obs.seq > end).limit(1)) is not None


async def _tally_codex(session: AsyncSession, windows: Collection[int]) -> _CodexTally:
    """Recompute these windows from the journal as the session has it: in a snapshot, or with the write lock held."""
    windows = sorted(set(windows))
    result = CodexRecompute(windows=len(windows))
    for window in windows:
        await _tally_window(session, window, result)
    parents = await _codex_parents(session, {owner for owner, _ in result.buckets})
    return _CodexTally(await _journal_end(session), parents, result)


async def _position(session: AsyncSession) -> int | None:
    return await session.scalar(select(_Cursor.seq).where(_Cursor.name == CODEX_CURSOR))


async def _tally_after(session: AsyncSession, position: int, limit: int) -> tuple[int, _CodexTally]:
    """Recompute the windows of the first ``limit`` response records after a position; the position they reach, too."""
    facts = (await session.execute(
        select(_Obs.seq, _Obs.occurred_at)
        .where(own(_Obs.origin_node), _Obs.kind == "ledger", _Obs.seq > position)
        .order_by(_Obs.seq).limit(max(1, limit))
    )).all()
    tally = await _tally_codex(session, {bucket_of(at) for _, at in facts if at is not None})
    tally.result.facts = len(facts)
    return facts[-1].seq if facts else position, tally


async def _advance(session: AsyncSession, position: int, to: int) -> bool:
    """Move the projection's position on; False when it is no longer where the facts were read from."""
    moved = await session.execute(update(_Cursor.__table__).where(
        _Cursor.name == CODEX_CURSOR, _Cursor.seq == position).values(seq=to, updated_at=utc_now()))
    return moved.rowcount == 1


async def _write_codex(
    session: AsyncSession, tally: _CodexTally, *, apply: bool, ledger_present: bool, labelled: set[str],
) -> None:
    """Compare a tally with the stored rows and write the difference, all threads at once.

    ``tally.result.write`` says what was, or without ``apply`` would be, written. The
    number of statements does not grow with the threads: the write lock is held while
    each waits for its turns on the event loop, so on a busy one their number is what
    every other writer waits for.
    """
    result, harness = tally.result, HarnessId.CODEX
    projects = await _codex_projects(session, tally.parents)
    quarters = {(owner, bucket.bucket_epoch) for owner, bucket in result.buckets}
    stored: dict[tuple, Row] = {}
    for chunk in batched(sorted(quarters), _QUARTERS_AT_ONCE) if ledger_present else ():
        rows = await _stored_rows(session, tuple_(_Bucket.source_id, _Bucket.bucket_epoch).in_(chunk))
        stored.update(((row.source_id, *_key_of(row)), row) for row in rows)
    now = utc_now()
    changed: list[dict] = []
    inserted = unchanged = 0
    for owner, bucket in result.buckets:
        row = stored.pop((owner, *_key_of(bucket)), None)
        if row is not None and _facts_of(row) == _facts_of(bucket) and row.harness == harness.value:
            unchanged += 1
            continue
        inserted += row is None
        changed.append(_usage_values(owner, harness, projects.get(owner), bucket, now))
    if apply:
        await (await session.connection()).run_sync(displace_imports, quarters)
        if changed:
            await _write_changed(session, changed)
    unlabelled = {owner: project for owner, project in projects.items() if owner not in labelled and ledger_present}
    relabelled = await _relabel(session, unlabelled, origins=sync_context.own_origins(), apply=apply)
    labelled.update(projects)
    result.write = BucketWrite(inserted, len(changed) - inserted, unchanged, len(stored), relabelled)


async def _write_changed(session: AsyncSession, rows: list[dict]) -> None:
    """Insert these rows; one that is there gets their facts and keeps its project."""
    # render_nulls: left out, a missing project would split the rows into a statement per run of equal columns.
    statement = sqlite_insert(_Bucket).execution_options(render_nulls=True)
    await session.execute(statement.on_conflict_do_update(
        index_elements=[_Bucket.source_id, _Bucket.bucket_epoch, _Bucket.model, _Bucket.service_tier],
        set_={name: statement.excluded[name] for name in (*_FACTS, "harness", "measured_at")}), rows)


async def _tally_window(session: AsyncSession, window: int, result: CodexRecompute) -> None:
    """Add one window's response records by owner, counted against every occurrence of their responses."""
    start, end = from_timestamp(window), from_timestamp(window + USAGE_BUCKET_SECONDS)
    facts, unreadable = await decoded(session, ledger_rows(_Obs.occurred_at >= start, _Obs.occurred_at < end))
    result.unreadable += unreadable
    # Copies of these responses outside the window: usually none, so nothing to decode twice.
    occurrences = list(facts)
    for chunk in id_chunks(value.response_id for _, value in facts if value.response_id):
        found, _ = await decoded(session, ledger_rows(
            _Obs.response_id.in_(chunk),
            or_(_Obs.occurred_at.is_(None), _Obs.occurred_at < start, _Obs.occurred_at >= end),
        ))
        occurrences += found
    counted = await counted_here(session, occurrences)
    tally = codex_window_buckets(facts, {seq for seq, _ in counted.values()})
    result.skipped.update(tally.skipped)
    result.buckets += [(owner, bucket) for owner, buckets in tally.buckets.items() for bucket in buckets]


async def _codex_parents(session: AsyncSession, owners: Collection[str]) -> dict[str, str | None]:
    """Owner thread -> its parent thread, from one response record of the thread.

    A log names its thread's parent on the same session line that names the session,
    so a record carries both or, read after an unparsable line dropped the file's
    context, neither: there the parent is unknown, not absent. Any record found by its
    session therefore gives the thread's own answer, the same whichever windows are
    recomputed together. There may be none yet: up to v1.18.2 a fork's log was read as
    its parent's. Only the first is read: a thread can have tens of thousands.
    """
    threads = func.json_each(json.dumps(list(owners))).table_valued("value", name="threads")
    parent = (
        select(_Obs.payload["parent_thread_id"].as_string())
        .where(own(_Obs.origin_node), _Obs.kind == "ledger", _Obs.session_id == threads.c.value)
        .order_by(_Obs.seq).limit(1).correlate(threads).scalar_subquery()
    )
    return dict((await session.execute(select(threads.c.value, parent))).tuples().all())


async def _codex_projects(session: AsyncSession, parents: dict[str, str | None]) -> dict[str, str | None]:
    """Owner thread -> project of its agents row, else of its parent thread's row.

    A Codex leader row carries its thread as ``session_id``, a sub-agent row as
    ``cc_tool_use_id`` (hook_translator ``_capture_codex_usage``). Of several rows
    for one thread, the oldest with a project wins.
    """
    by_thread: dict[str, str] = {}
    for chunk in id_chunks([*parents, *(parent for parent in parents.values() if parent)]):
        rows = (await session.execute(
            select(AgentModel.role, AgentModel.session_id, AgentModel.cc_tool_use_id, AgentModel.project_id)
            .where(
                AgentModel.harness == HarnessId.CODEX.value, AgentModel.project_id.is_not(None),
                or_(and_(AgentModel.role == LEADER_ROLE, AgentModel.session_id.in_(chunk)),
                    # Not empty: said, as it is the condition of the column's partial index. Without
                    # it this reads the whole table, with the write lock held.
                    and_(AgentModel.cc_tool_use_id.in_(chunk), AgentModel.cc_tool_use_id != "")),
            )
            .order_by(AgentModel.created_at)
        )).all()
        for role, session_id, tool_use_id, project_id in rows:
            thread = session_id if role == LEADER_ROLE else tool_use_id
            if thread:
                by_thread.setdefault(thread, project_id)
    return {owner: by_thread.get(owner) or by_thread.get(parent or "") for owner, parent in parents.items()}
