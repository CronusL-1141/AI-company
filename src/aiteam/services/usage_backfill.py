"""Backfill of the time-bucketed usage ledger from what is still on disk (docs/usage-overview-design.md §4.5).

Previews by default: opens the database read-only and reports, per harness and local
day, the buckets a backfill would hold and where they come from. Applying compares
with the same ledger the live capture writes. A second run over the same facts
changes nothing and usage the live capture already wrote is counted once.

* Claude Code: the transcripts still on disk of agents rows. A sub-agent's file is
  found as the re-measure finds it (stored path, else by its cc id); a main session's
  by its stored path, else ``<projects>/*/<session id>.jsonl``, for the oldest Leader
  row of each session (the row the live capture writes). Left out: Codex rows, rows
  marked as excluded from attribution, rows still in flight (busy or active in the
  last 30 minutes: the live capture is still writing them), and a second row on a
  file another row already claimed. Prices are filled on new or matching buckets
  using the same parser as live capture. Existing usage and amounts are retained.
* Codex: every bucket window of this node's usage journal is recomputed from the
  journal.
* What the Codex requests cost: charges an earlier version left without their thread get
  it, requests it did not charge are entered for the running service to price, and the
  sums per session and bucket are compared with the charges and made again where they
  differ (aiteam.storage.codex_charge_history, aiteam.storage.pricing_usage_buckets). Sums
  without a usage row of the same session and bucket are counted: no page shows them.
  Nothing is priced here, and no amount is changed.

Nothing is ever deleted: a bucket whose file has since disappeared stays as it is.
Runs in its own process (the ``aiteam usage backfill`` command); parsing every
transcript on disk is minutes of work, never done inside the API.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime
from itertools import batched
from pathlib import Path

from sqlalchemy import func, or_, select, text
from sqlalchemy.engine import URL

from aiteam.api import agent_context, session_probe
from aiteam.clock import from_timestamp, utc_now
from aiteam.services.token_attribution import parse_transcript_usage
from aiteam.services.usage_buckets import as_claude_buckets
from aiteam.services.usage_coverage import LEADER_ROLE, is_in_flight
from aiteam.storage.codex_charge_history import ChargeCompletion, CodexChargeHistory
from aiteam.storage.connection import begin_write, get_session
from aiteam.storage.engine_pool import engine_pool
from aiteam.storage.models import (
    AgentModel,
    CodexUsageChargeModel,
    PricingUsageBucketModel,
    ProjectModel,
    UsageTimeBucketModel,
)
from aiteam.storage.partition import measured_origins, within
from aiteam.storage.pricing_usage_buckets import SAME_CELL, without_usage, write_sums, wrong_sums
from aiteam.storage.usage_buckets import (
    BucketWrite,
    ClaudeBucketBackfill,
    UsageBucketStore,
    backfill_claude_source_buckets,
)
from aiteam.types import TOKEN_LAYERS, HarnessId, PricingClaudeBucket, UsageBucket
from aiteam.usage_tally import BucketKey

logger = logging.getLogger(__name__)

# Codex windows recomputed per transaction: a few thousand facts, a short write lock.
CODEX_WINDOWS_PER_TRANSACTION = 40
# Codex responses completed per transaction, and buckets whose sums are made again in one.
_RESPONSES_PER_TRANSACTION = 2000
_SUMS_PER_TRANSACTION = 200
# About what the running service prices beside its other work, a second of every tick
# (codex_usage_recorder): 65,000 measured on a busy machine, 170,000 on an idle one.
PRICED_PER_MINUTE = 100_000


class BackfillRefusedError(RuntimeError):
    """The backfill cannot write to this database (nothing was written)."""


@dataclass
class DayStat:
    """One harness's backfillable buckets on one local day."""

    buckets: int = 0
    requests: int = 0
    sources: set[str] = field(default_factory=set)


@dataclass
class AmountsReport:
    """What the charges lacked, how many sums were not what the charges come to, and how many have no usage.

    ``without_usage`` is counted last: a preview also finds the cells whose usage it has yet to fill in.
    """

    charges: ChargeCompletion = field(default_factory=ChargeCompletion)
    wrong_sums: int = 0
    without_usage: int = 0

    @property
    def minutes_to_price(self) -> int:
        """About how long the running service takes to price what was entered, rounded up."""
        return -(-self.charges.entered // PRICED_PER_MINUTE)


@dataclass
class ClaudeAmountsReport:
    """How many locally measured Claude Code requests gain or still lack an amount."""

    newly_priced: int = 0
    unpriced: Counter[str] = field(default_factory=Counter)

    @property
    def remaining_requests(self) -> int:
        return self.unpriced.total()


@dataclass
class BackfillReport:
    db: str
    applied: bool
    ledger_present: bool
    claude_amounts_present: bool = False
    # harness -> how its candidate sources fared (found, transcript_gone, in_flight, ...)
    sources: dict[str, Counter[str]] = field(default_factory=lambda: defaultdict(Counter))
    days: dict[tuple[str, date], DayStat] = field(default_factory=lambda: defaultdict(DayStat))
    writes: dict[str, BucketWrite] = field(default_factory=lambda: defaultdict(BucketWrite))
    # Claude Code requests without a timestamp (counted on the row, in no bucket).
    unbucketed_requests: int = 0
    # Codex response records left out, by reason; unreadable stored facts.
    codex_skipped: Counter[str] = field(default_factory=Counter)
    codex_unreadable: int = 0
    # Claude Code sources whose buckets do not add up to their agents row (a row
    # measured before its file last grew; the next measurement rewrites it).
    rows_behind_file: int = 0
    # The amounts of Codex requests; None on a database whose tables lack what they need.
    amounts: AmountsReport | None = None
    claude_amounts: ClaudeAmountsReport = field(default_factory=ClaudeAmountsReport)

    def earliest_day(self, harness: str) -> date | None:
        days = [day for (name, day) in self.days if name == harness]
        return min(days) if days else None


@dataclass(frozen=True)
class _Candidate:
    agent_id: str
    path: Path
    project_id: str | None
    layers: tuple[int | None, ...]  # the row's stored four layers


def _backfill_url(db_path: Path, *, apply: bool) -> str:
    # The pool takes a string. Let SQLAlchemy encode its layer around SQLite's file URI.
    return str(URL.create("sqlite+aiosqlite", database=db_path.absolute().as_uri(),
                          query={"mode": "rw" if apply else "ro", "uri": "true"}))


def readonly_url(db_path: Path) -> str:
    return _backfill_url(db_path, apply=False)


def local_day(epoch: int) -> date:
    """The local calendar day (this machine's time zone rules) a bucket starts on."""
    return from_timestamp(epoch).astimezone().date()


async def run_backfill(
    db_path: Path, *, apply: bool, now: datetime | None = None,
    progress: Callable[[str], None] | None = None,
) -> BackfillReport:
    """Plan (or, with ``apply``, write) the ledger's backfill for the database at ``db_path``."""
    url = _backfill_url(db_path, apply=apply)
    try:
        ledger_present = bool(await _columns(url, UsageTimeBucketModel.__tablename__))
        claude_amounts_present = bool(await _columns(url, PricingUsageBucketModel.__tablename__))
        amounts_present = ledger_present and claude_amounts_present and (
            "source_id" in await _columns(url, CodexUsageChargeModel.__tablename__))
        if apply and not amounts_present:
            raise BackfillRefusedError(
                "数据库里还没有分时账本或金额汇总的表：先以新版本启动一次 API（启动时建表），再执行 --apply")
        report = BackfillReport(
            db=str(db_path), applied=apply, ledger_present=ledger_present,
            claude_amounts_present=claude_amounts_present,
        )
        await _backfill_claude(url, report, now=now or utc_now(), progress=progress)
        await _backfill_codex(url, report, progress=progress)
        if amounts_present:
            report.amounts = await _backfill_amounts(url, apply=apply, progress=progress)
        return report
    finally:
        await engine_pool.get_engine(url).dispose()


async def _columns(url: str, table: str) -> set[str]:
    """The columns of a table; none before the API has made it."""
    async with get_session(url) as session:
        return set(await session.scalars(text("SELECT name FROM pragma_table_info(:name)").bindparams(name=table)))


def _note(report: BackfillReport, harness: HarnessId, source_id: str, buckets: list[UsageBucket]) -> None:
    for bucket in buckets:
        stat = report.days[(harness.value, local_day(bucket.bucket_epoch))]
        stat.buckets += 1
        stat.requests += bucket.requests
        stat.sources.add(source_id)


# ---------------------------------------------------------------- Claude Code


async def _claude_unpriced(url: str, report: BackfillReport) -> dict[str, int]:
    """The baseline of unpriced requests per source, using only this machine's usage and amounts."""
    if not report.ledger_present:
        return {}
    usage, price = UsageTimeBucketModel, PricingUsageBucketModel
    query = select(usage.source_id).where(
        usage.harness == HarnessId.CLAUDE_CODE.value,
        within(usage.origin_node, measured_origins()),
    ).group_by(usage.source_id)
    unpriced = usage.requests
    if report.claude_amounts_present:
        query = query.outerjoin(price, SAME_CELL)
        unpriced = func.max(usage.requests - func.coalesce(price.priced_requests, 0), 0)
    async with get_session(url) as session:
        return dict((await session.execute(query.add_columns(func.sum(unpriced)))).tuples().all())


async def _backfill_claude(
    url: str, report: BackfillReport, *, now: datetime, progress: Callable[[str], None] | None,
) -> None:
    harness = HarnessId.CLAUDE_CODE
    counts = report.sources[harness.value]
    unpriced = await _claude_unpriced(url, report)
    reasons = report.claude_amounts.unpriced
    write = ClaudeBucketBackfill()

    def skip(source_id: str, reason: str) -> None:
        counts[reason] += 1
        reasons[reason] += unpriced.pop(source_id, 0)

    candidates = list(_claude_candidates(await _claude_rows(url), skip=skip, now=now))
    for done, candidate in enumerate(candidates, 1):
        if progress is not None and done % 100 == 0:
            progress(f"Claude Code：已解析 {done}/{len(candidates)} 份 transcript")
        usage = parse_transcript_usage(candidate.path)
        if usage:
            report.unbucketed_requests += int(usage.get("unbucketed_requests") or 0)
        if not usage or not usage["buckets"]:
            skip(candidate.agent_id, "no_usage" if candidate.path.is_file() else "transcript_gone")
            continue
        counts["found"] += 1
        buckets, pricing = as_claude_buckets(usage["buckets"])
        if candidate.layers != tuple(usage[name] for name in TOKEN_LAYERS):
            report.rows_behind_file += 1
        _note(report, harness, candidate.agent_id, buckets)
        write += await _write_claude(url, report, candidate, buckets, pricing)
        unpriced.pop(candidate.agent_id, None)
    if counts["found"]:
        report.writes[harness.value] = write.write
    report.claude_amounts.newly_priced = write.newly_priced
    # Compared sources use the counts from their transaction, which incorporate both additions
    # and new prices. Only sources that were left alone keep their earlier counts.
    reasons["unmatched_source"] = sum(unpriced.values())
    reasons["mismatched_usage"] = write.mismatched_requests
    reasons["unpriced_usage"] = write.matching_unpriced_requests


async def _write_claude(
    url: str, report: BackfillReport, candidate: _Candidate, buckets: list[UsageBucket],
    pricing: dict[BucketKey, PricingClaudeBucket],
) -> ClaudeBucketBackfill:
    async with get_session(url) as session:
        if report.applied:
            await begin_write(session)
            project_id = await session.scalar(
                select(AgentModel.project_id).where(AgentModel.id == candidate.agent_id))
        else:
            project_id = candidate.project_id
        return await backfill_claude_source_buckets(
            session, source_id=candidate.agent_id, project_id=project_id, buckets=buckets, pricing=pricing,
            apply=report.applied, ledger_present=report.ledger_present, amounts_present=report.claude_amounts_present,
        )


async def _claude_rows(url: str) -> list:
    query = (
        select(
            AgentModel.id, AgentModel.role, AgentModel.session_id, AgentModel.cc_tool_use_id,
            AgentModel.transcript_path, ProjectModel.root_path, AgentModel.status, AgentModel.last_active_at,
            AgentModel.project_id, *(getattr(AgentModel, name) for name in TOKEN_LAYERS),
        )
        .outerjoin(ProjectModel, ProjectModel.id == AgentModel.project_id)
        .where(
            within(AgentModel.origin_node, measured_origins()),
            or_(AgentModel.harness.is_(None), AgentModel.harness != HarnessId.CODEX.value),
            AgentModel.attribution_exclusion.is_(None),
        )
        .order_by(AgentModel.created_at, AgentModel.id)
    )
    async with get_session(url) as session:
        return list((await session.execute(query)).all())


def _claude_candidates(
    rows: list, *, skip: Callable[[str, str], None], now: datetime,
) -> Iterator[_Candidate]:
    """Rows to backfill with their transcript, oldest first."""
    index = agent_context.build_transcript_index(force=True)
    projects = session_probe._claude_projects_dir()  # noqa: SLF001 - the one place this layout is spelled
    sessions_seen: set[str] = set()
    claimed: set[Path] = set()
    for (agent_id, role, session_id, cc_id, stored, root, status, active_at, project_id, *layers) in rows:
        if role == LEADER_ROLE:
            if not session_id or session_id in sessions_seen:
                skip(agent_id, "not_the_session_row")
                continue
            sessions_seen.add(session_id)
        if is_in_flight(status, active_at, now):
            skip(agent_id, "in_flight")
            continue
        if role == LEADER_ROLE:
            path = _main_transcript(projects, stored, session_id)
        else:
            path = agent_context.locate_transcript(
                stored_path=stored, cc_tool_use_id=cc_id, session_id=session_id, project_root=root, index=index,
            )
        if path is None:
            skip(agent_id, "transcript_gone" if stored else "no_transcript")
            continue
        resolved = path.resolve()
        if resolved in claimed:
            skip(agent_id, "shared_transcript")
            continue
        claimed.add(resolved)
        yield _Candidate(agent_id, path, project_id, tuple(layers))


def _main_transcript(projects: Path, stored: str | None, session_id: str) -> Path | None:
    if stored and Path(stored).is_file():
        return Path(stored)
    return next((path for path in projects.glob(f"*/{session_id}.jsonl") if path.is_file()), None)


# ---------------------------------------------------------------- Codex


async def _backfill_codex(url: str, report: BackfillReport, *, progress: Callable[[str], None] | None) -> None:
    store = UsageBucketStore(url)
    windows = await store.codex_windows()
    counts = report.sources[HarnessId.CODEX.value]
    owners: set[str] = set()
    labelled: set[str] = set()
    for offset in range(0, len(windows), CODEX_WINDOWS_PER_TRANSACTION):
        if progress is not None and offset and offset % (CODEX_WINDOWS_PER_TRANSACTION * 25) == 0:
            progress(f"Codex：已重算 {offset}/{len(windows)} 个桶窗口")
        chunk = windows[offset:offset + CODEX_WINDOWS_PER_TRANSACTION]
        result = await store.recompute_codex(
            chunk, apply=report.applied, ledger_present=report.ledger_present, labelled=labelled)
        report.writes[HarnessId.CODEX.value] += result.write
        report.codex_skipped.update(result.skipped)
        report.codex_unreadable += result.unreadable
        for owner, bucket in result.buckets:
            owners.add(owner)
            _note(report, HarnessId.CODEX, owner, [bucket])
    counts["found"] = len(owners)


# ---------------------------------------------------------------- what the Codex requests cost


async def _backfill_amounts(url: str, *, apply: bool, progress: Callable[[str], None] | None) -> AmountsReport:
    report = AmountsReport()
    history = CodexChargeHistory(url)
    unfinished = await history.unfinished()
    for done, chunk in enumerate(batched(unfinished, _RESPONSES_PER_TRANSACTION)):
        if progress is not None and done and done % 25 == 0:
            progress(f"金额：已核对 {done * _RESPONSES_PER_TRANSACTION}/{len(unfinished)} 次请求")
        report.charges.add(await history.complete(chunk, apply=apply))
    async with get_session(url) as session:
        wrong = await wrong_sums(session)
    report.wrong_sums = sum(wrong.values())
    if apply:
        for chunk in batched(wrong, _SUMS_PER_TRANSACTION):
            async with get_session(url) as session:
                await begin_write(session)
                await write_sums(session, chunk)
    async with get_session(url) as session:
        report.without_usage = await without_usage(session)
    return report
