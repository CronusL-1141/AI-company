"""Backfill of the time-bucketed usage ledger from what is still on disk (docs/usage-overview-design.md §4.5).

Previews by default: opens the database read-only and reports, per harness and local
day, the buckets a backfill would hold and where they come from. ``apply`` writes
through the same compare-and-overwrite entry the live capture uses
(aiteam.storage.usage_buckets), so running it twice changes nothing the second time
and a source the live capture already wrote is not counted again.

* Claude Code: the transcripts still on disk of agents rows. A sub-agent's file is
  found as the re-measure finds it (stored path, else by its cc id); a main session's
  by its stored path, else ``<projects>/*/<session id>.jsonl``, for the oldest Leader
  row of each session (the row the live capture writes). Left out: Codex rows, rows
  marked as excluded from attribution, rows still in flight (busy or active in the
  last 30 minutes: the live capture is still writing them), and a second row on a
  file another row already claimed.
* Codex: every bucket window of this node's usage journal is recomputed from the
  journal.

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
from pathlib import Path

from sqlalchemy import or_, select, text
from sqlalchemy.engine import URL

from aiteam.api import agent_context, session_probe
from aiteam.clock import from_timestamp, utc_now
from aiteam.services.token_attribution import parse_transcript_usage
from aiteam.services.usage_buckets import as_buckets
from aiteam.services.usage_coverage import LEADER_ROLE, is_in_flight
from aiteam.storage.connection import begin_write, get_session
from aiteam.storage.engine_pool import engine_pool
from aiteam.storage.models import AgentModel, ProjectModel, UsageTimeBucketModel
from aiteam.storage.partition import own
from aiteam.storage.usage_buckets import BucketWrite, UsageBucketStore, write_source_buckets
from aiteam.types import TOKEN_LAYERS, HarnessId, UsageBucket

logger = logging.getLogger(__name__)

# Codex windows recomputed per transaction: a few thousand facts, a short write lock.
CODEX_WINDOWS_PER_TRANSACTION = 40


class BackfillRefusedError(RuntimeError):
    """The backfill cannot write to this database (nothing was written)."""


@dataclass
class DayStat:
    """One harness's backfillable buckets on one local day."""

    buckets: int = 0
    requests: int = 0
    sources: set[str] = field(default_factory=set)


@dataclass
class BackfillReport:
    db: str
    applied: bool
    ledger_present: bool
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
        ledger_present = await _ledger_present(url)
        if apply and not ledger_present:
            raise BackfillRefusedError(
                "数据库里还没有分时账本的表：先以新版本启动一次 API（启动时建表），再执行 --apply")
        report = BackfillReport(db=str(db_path), applied=apply, ledger_present=ledger_present)
        await _backfill_claude(url, report, now=now or utc_now(), progress=progress)
        await _backfill_codex(url, report, progress=progress)
        return report
    finally:
        await engine_pool.get_engine(url).dispose()


async def _ledger_present(url: str) -> bool:
    async with get_session(url) as session:
        found = await session.scalar(text(
            "SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name = :name",
        ).bindparams(name=UsageTimeBucketModel.__tablename__))
    return bool(found)


def _note(report: BackfillReport, harness: HarnessId, source_id: str, buckets: list[UsageBucket]) -> None:
    for bucket in buckets:
        stat = report.days[(harness.value, local_day(bucket.bucket_epoch))]
        stat.buckets += 1
        stat.requests += bucket.requests
        stat.sources.add(source_id)


# ---------------------------------------------------------------- Claude Code


async def _backfill_claude(
    url: str, report: BackfillReport, *, now: datetime, progress: Callable[[str], None] | None,
) -> None:
    counts = report.sources[HarnessId.CLAUDE_CODE.value]
    candidates = list(_claude_candidates(await _claude_rows(url), counts, now=now))
    for done, candidate in enumerate(candidates, 1):
        if progress is not None and done % 100 == 0:
            progress(f"Claude Code：已解析 {done}/{len(candidates)} 份 transcript")
        usage = parse_transcript_usage(candidate.path)
        if not usage or not usage["buckets"]:
            counts["no_usage"] += 1
            continue
        counts["found"] += 1
        report.unbucketed_requests += int(usage.get("unbucketed_requests") or 0)
        buckets = as_buckets(usage["buckets"])
        if candidate.layers != tuple(usage[name] for name in TOKEN_LAYERS):
            report.rows_behind_file += 1
        _note(report, HarnessId.CLAUDE_CODE, candidate.agent_id, buckets)
        report.writes[HarnessId.CLAUDE_CODE.value] += await _write_claude(url, report, candidate, buckets)


async def _write_claude(
    url: str, report: BackfillReport, candidate: _Candidate, buckets: list[UsageBucket],
) -> BucketWrite:
    async with get_session(url) as session:
        if report.applied:
            await begin_write(session)
            project_id = await session.scalar(
                select(AgentModel.project_id).where(AgentModel.id == candidate.agent_id))
        else:
            project_id = candidate.project_id
        return await write_source_buckets(
            session, source_id=candidate.agent_id, harness=HarnessId.CLAUDE_CODE, project_id=project_id,
            buckets=buckets, apply=report.applied, ledger_present=report.ledger_present,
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
            own(AgentModel.origin_node),
            or_(AgentModel.harness.is_(None), AgentModel.harness != HarnessId.CODEX.value),
            AgentModel.attribution_exclusion.is_(None),
        )
        .order_by(AgentModel.created_at, AgentModel.id)
    )
    async with get_session(url) as session:
        return list((await session.execute(query)).all())


def _claude_candidates(rows: list, counts: Counter[str], *, now: datetime) -> Iterator[_Candidate]:
    """Rows to backfill with their transcript, oldest first; ``counts`` notes why others are left out."""
    index = agent_context.build_transcript_index(force=True)
    projects = session_probe._claude_projects_dir()  # noqa: SLF001 - the one place this layout is spelled
    sessions_seen: set[str] = set()
    claimed: set[Path] = set()
    for (agent_id, role, session_id, cc_id, stored, root, status, active_at, project_id, *layers) in rows:
        if role == LEADER_ROLE:
            if not session_id or session_id in sessions_seen:
                counts["not_the_session_row"] += 1
                continue
            sessions_seen.add(session_id)
        if is_in_flight(status, active_at, now):
            counts["in_flight"] += 1
            continue
        if role == LEADER_ROLE:
            path = _main_transcript(projects, stored, session_id)
        else:
            path = agent_context.locate_transcript(
                stored_path=stored, cc_tool_use_id=cc_id, session_id=session_id, project_root=root, index=index,
            )
        if path is None:
            counts["transcript_gone" if stored else "no_transcript"] += 1
            continue
        resolved = path.resolve()
        if resolved in claimed:
            counts["shared_transcript"] += 1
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
    for offset in range(0, len(windows), CODEX_WINDOWS_PER_TRANSACTION):
        if progress is not None and offset and offset % (CODEX_WINDOWS_PER_TRANSACTION * 25) == 0:
            progress(f"Codex：已重算 {offset}/{len(windows)} 个桶窗口")
        chunk = windows[offset:offset + CODEX_WINDOWS_PER_TRANSACTION]
        result = await store.recompute_codex(chunk, apply=report.applied, ledger_present=report.ledger_present)
        report.writes[HarnessId.CODEX.value] += result.write
        report.codex_skipped.update(result.skipped)
        report.codex_unreadable += result.unreadable
        for owner, bucket in result.buckets:
            owners.add(owner)
            _note(report, HarnessId.CODEX, owner, [bucket])
    counts["found"] = len(owners)
