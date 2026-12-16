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
  buckets it wrote, so every fact is projected even across a crash. Recomputing
  from the journal rather than adding to a bucket makes the realtime pass and the
  backfill (:meth:`UsageBucketStore.recompute_codex`) agree, whichever runs first
  or twice. Only this node's facts are projected (aiteam.storage.partition); the
  buckets of another node arrive by sync.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import NamedTuple

from sqlalchemy import Row, Text, and_, func, insert, or_, select, type_coerce, update
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncSession

from aiteam.clock import from_timestamp, utc_now
from aiteam.services.usage_buckets import CodexWindow, codex_window_buckets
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
from aiteam.sync import context as sync_context
from aiteam.types import TOKEN_LAYERS, HarnessId, PricingClaudeBucket, UsageBucket
from aiteam.usage_tally import USAGE_BUCKET_SECONDS, BucketKey, bucket_of

CODEX_CURSOR = "codex_ledger"
# Facts one realtime pass reads at most; a backlog drains over later passes.
CODEX_FACTS_PER_PASS = 2000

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


async def _stored_buckets(
    session: AsyncSession, source_id: str, epochs: Collection[int] | None = None,
) -> dict[BucketKey, Row]:
    # Columns, not ORM objects: a long session has a thousand buckets, compared on every capture.
    query = select(
        _Bucket.bucket_epoch, _Bucket.model, _Bucket.service_tier, *(getattr(_Bucket, name) for name in _FACTS),
        _Bucket.harness, _Bucket.origin_node,
    ).where(_Bucket.source_id == source_id, ~imported(_Bucket.origin_node))
    if epochs is not None:
        query = query.where(_Bucket.bucket_epoch.in_(list(epochs)))
    return {_key_of(row): row for row in (await session.execute(query)).all()}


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
    epochs: Collection[int] | None = None,
    relabel: bool = True,
    apply: bool = True,
    ledger_present: bool = True,
) -> BucketWrite:
    """Compare a source's buckets with its stored rows and write the difference.

    Runs in the caller's transaction, which must already hold the write lock when
    ``apply`` (``connection.begin_write``, or a write made before). ``epochs`` limits
    the comparison to those buckets (a Codex window); otherwise ``buckets`` is the
    source's whole measurement. ``relabel=False`` when its rows were given
    ``project_id`` before in the same run. With ``apply=False`` nothing is written and the
    result says what would have been; ``ledger_present=False`` plans against a
    database whose ledger table does not exist yet (every bucket would be new).
    Claude Code amounts share the transaction with their usage. An unchanged
    cell can gain an amount, and retains any amount already settled.
    """
    if not ledger_present:
        if apply:
            raise ValueError("cannot write a ledger whose table does not exist")
        return BucketWrite(inserted=sum(1 for _ in buckets))
    buckets = list(buckets)
    if apply and buckets:
        conn = await session.connection()
        await conn.run_sync(_displace_measured, source_id, harness, {bucket.bucket_epoch for bucket in buckets})
    stored = await _stored_buckets(session, source_id, epochs)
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
        if apply:
            facts = dict(zip(_FACTS, _facts_of(bucket), strict=True))
            await session.execute(update(_Bucket).where(
                _Bucket.source_id == source_id, _Bucket.bucket_epoch == bucket.bucket_epoch,
                _Bucket.model == bucket.model, _Bucket.service_tier == bucket.service_tier,
            ).values(**facts, harness=harness.value, measured_at=now))
    if inserts and apply:
        await session.execute(insert(_Bucket), inserts)
    if apply and amounts:
        await write_claude_amounts(
            session, source_id, amounts, await stored_claude_amounts(session, source_id), apply=True,
        )
    origins = claude_origins if is_claude else sync_context.own_origins()
    relabelled = await _relabel(session, source_id, project_id, origins=origins, apply=apply) if relabel else 0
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
    session: AsyncSession, source_id: str, project_id: str | None, *, origins: Origins, apply: bool,
) -> int:
    """Give this node's measurements of a source its current project."""
    others = and_(_Bucket.source_id == source_id, within(_Bucket.origin_node, origins), ~imported(_Bucket.origin_node),
                  _Bucket.project_id.is_distinct_from(project_id))
    if apply:
        return (await session.execute(update(_Bucket).where(others).values(project_id=project_id))).rowcount
    return int(await session.scalar(select(func.count()).select_from(_Bucket).where(others)) or 0)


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
            result = await _recompute_codex_windows(
                session, windows, apply=True, ledger_present=True, labelled=set())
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
        labelled: set[str] | None = None,
    ) -> CodexRecompute:
        """Recompute these windows from the journal in one transaction (the backfill's unit).

        ``labelled``: the threads whose rows earlier transactions of the run gave their
        project, added to here. A thread's rows are all labelled with its first window; a
        preview, which writes nothing, would count them again with each one.
        """
        async with get_session(self._db_url) as session:
            if apply:
                await begin_write(session)
            return await _recompute_codex_windows(
                session, set(windows), apply=apply, ledger_present=ledger_present,
                labelled=set() if labelled is None else labelled)


async def _recompute_codex_windows(
    session: AsyncSession, windows: set[int], *, apply: bool, ledger_present: bool, labelled: set[str],
) -> CodexRecompute:
    result = CodexRecompute(windows=len(windows))
    tallied = {window: await _tally_window(session, window, result) for window in sorted(windows)}
    owners = {owner for tally in tallied.values() for owner in tally.buckets}
    projects = await _codex_projects(session, await _codex_parents(session, owners))
    for window, tally in tallied.items():
        for owner, buckets in tally.buckets.items():
            result.write += await write_source_buckets(
                session, source_id=owner, harness=HarnessId.CODEX, project_id=projects.get(owner),
                buckets=buckets, epochs=(window,), relabel=owner not in labelled,
                apply=apply, ledger_present=ledger_present,
            )
            labelled.add(owner)
            result.buckets += [(owner, bucket) for bucket in buckets]
    return result


async def _tally_window(session: AsyncSession, window: int, result: CodexRecompute) -> CodexWindow:
    """One window's response records by owner, counted against every occurrence of their responses."""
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
    return tally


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
    for chunk in id_chunks(owners):
        found.update((await session.execute(
            select(_Obs.session_id, func.min(parent))
            .where(own(_Obs.origin_node), _Obs.kind == "ledger",
                   _Obs.session_id.in_(chunk), parent.is_not(None))
            .group_by(_Obs.session_id)
        )).tuples().all())
    return found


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
                    AgentModel.cc_tool_use_id.in_(chunk)),
            )
            .order_by(AgentModel.created_at)
        )).all()
        for role, session_id, tool_use_id, project_id in rows:
            thread = session_id if role == LEADER_ROLE else tool_use_id
            if thread:
                by_thread.setdefault(thread, project_id)
    return {owner: by_thread.get(owner) or by_thread.get(parent or "") for owner, parent in parents.items()}
