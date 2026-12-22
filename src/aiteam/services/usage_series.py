"""Usage over time: the ledger by local day or hour (docs/usage-overview-design.md §5).

Two things are put on the steps and groups every series shares (aiteam.services.series_frame):

* the numbers of each step, the four layers apart and never summed;
* what a step without a number means (:class:`_Evidence`). No data is not zero: nothing
  was used only where the metering ran and no session shows otherwise.

One series (:func:`usage_series`) and all those of the overview page (:func:`usage_overview`)
are cut out of the same readings (:class:`_Reading`), all taken in one snapshot of the database.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from aiteam.local_steps import LocalClock, StepAxis
from aiteam.services.overview_frame import SPLITS, overview, overview_frame
from aiteam.services.series_frame import GroupedSteps, Ledger, read_ledger, recorded_from
from aiteam.storage import usage_series as store
from aiteam.storage.partition import is_imported
from aiteam.storage.usage_series import USAGE_SUMS, LedgerPart, OpenRows, StepUsage
from aiteam.types import (
    HarnessId,
    OverviewQuery,
    SeriesQuery,
    UsageMetering,
    UsageOverview,
    UsageScope,
    UsageSeries,
    UsageSeriesBucket,
    UsageSeriesGrain,
    UsageSeriesGrouping,
    UsageStepState,
)

# Hosts whose ledger rows are projected from a journal nothing prunes: complete from the
# first row on. A Claude Code transcript is deleted by its host, so what was filled in
# afterwards may lack sessions, and only live metering is complete.
_JOURNALED = frozenset({HarnessId.CODEX.value})
_NO_HOST = ""


async def usage_series(db_url: str, query: SeriesQuery, *, now: datetime) -> UsageSeries:
    """The usage in scope of each step asked for, split by ``group_by``."""
    async with store.snapshot(db_url) as session:
        record = await _read_record(session, [query.group_by], query.scope, now=now)
        axis = record.ledger.clock.axis(query.grain, query.span, record.ledger.now)
        reading = await _read_axis(session, record, axis, [query.group_by])
    return reading.series(range(len(axis.steps)), query.group_by, fold=query.fold)


async def usage_overview(db_url: str, query: OverviewQuery, *, now: datetime) -> UsageOverview[UsageSeries]:
    """The usage in scope of the last year and of the range asked for."""
    async with store.snapshot(db_url) as session:
        record = await _read_record(session, SPLITS, query.scope, now=now)
        frame = overview_frame(record.ledger, query, record.starts)
        readings = {axis.grain: await _read_axis(session, record, axis, SPLITS) for axis in frame.axes}
    return overview(frame, lambda stretch, grouping, fold: (
        readings[stretch.axis.grain].series(stretch.steps, grouping, fold=fold)))


@dataclass(frozen=True)
class _Record:
    """What is on record in scope, whichever steps are asked for."""

    ledger: Ledger
    scope: UsageScope
    starts: int | None
    metering: dict[str, _Metering]
    facts: dict[str, Any]  # as every series of an answer states them


async def _read_record(
    session: AsyncSession, groupings: Collection[UsageSeriesGrouping], scope: UsageScope, *, now: datetime,
) -> _Record:
    ledger = await read_ledger(session, groupings, now=now)
    starts = await recorded_from(session, ledger, scope.origin)
    clock, on_machine = ledger.clock, ledger.of_machine(scope.origin)
    metering = {harness: _Metering.of(harness, on_machine) for harness in sorted({p.harness for p in on_machine})}
    last_used = max((part.last for part in on_machine if scope.keeps(part.project_id, part.origin_node, part.harness)),
                    default=None)
    return _Record(ledger, scope, starts, metering, {
        "utc_offset_minutes": clock.offset_at(ledger.now) // 60,
        "coverage": {harness: since.days(clock) for harness, since in metering.items()},
        "recorded_from": None if starts is None else clock.day(starts),
        "last_used_at": None if last_used is None else clock.moment(last_used),
        "generated_at": now.isoformat(),
    })


# ---------------------------------------------------------------- steps


async def _read_axis(
    session: AsyncSession, record: _Record, axis: StepAxis, groupings: Sequence[UsageSeriesGrouping],
) -> _Reading:
    return _Reading(record, axis, groupings, usage=await store.step_usage(session, axis, groupings, record.scope),
                    opened=await store.open_rows(session, axis, record.scope))


class _Reading:
    """The steps of one axis: what was used in each, in the groups of ``groupings``, and what else is known of it."""

    def __init__(
        self, record: _Record, axis: StepAxis, groupings: Sequence[UsageSeriesGrouping], *,
        usage: list[StepUsage], opened: list[OpenRows],
    ) -> None:
        self._record, self._axis = record, axis
        self._known = _what_is_known(record, axis, usage, opened)
        self._used = {
            grouping: GroupedSteps(axis, record.ledger.palette(grouping), usage, place)
            for place, grouping in enumerate(groupings)
        }
        self._bucket = cache(self._make_bucket)  # a step that is in two series is made once

    def series(self, steps: range, grouping: UsageSeriesGrouping, *, fold: bool) -> UsageSeries:
        """These steps, by their place on the axis."""
        requests: Counter[str] = Counter()
        for index in steps:
            for key, sums in self._used[grouping].sums[index].items():
                requests[key] += sums[-1]
        return UsageSeries(
            grain=self._axis.grain, span=len(steps), group_by=grouping,
            groups=self._used[grouping].palette.groups(requests, fold=fold),
            buckets=[self._bucket(index, grouping, fold) for index in steps], **self._record.facts,
        )

    def _make_bucket(self, index: int, grouping: UsageSeriesGrouping, fold: bool) -> UsageSeriesBucket:
        values = {key: dict(zip(USAGE_SUMS, sums, strict=True))
                  for key, sums in self._used[grouping].shown(index, fold=fold).items()}
        return UsageSeriesBucket(start=self._axis.steps[index].label, values=values, **self._known[index])


def _what_is_known(
    record: _Record, axis: StepAxis, usage: Iterable[StepUsage], opened: Iterable[OpenRows],
) -> list[dict[str, Any]]:
    """Of each step, the fields of its bucket that hold however its usage is split."""
    evidence = _Evidence(axis, opened, record.metering)
    hosts: dict[int, set[str]] = defaultdict(set)
    for row in usage:
        hosts[row.step].add(row.harness)
    known = []
    for index, step in enumerate(axis.steps):
        metered = hosts[step.key]
        upcoming = step.start > record.ledger.now and not metered
        unmeasured = {} if upcoming else evidence.unmeasured(index, metered)
        if upcoming:
            state = UsageStepState.UPCOMING
        elif record.starts is None or step.end <= record.starts:
            state = UsageStepState.NO_RECORD
        elif unmeasured:
            state = UsageStepState.PARTIAL if metered else UsageStepState.UNMEASURED
        else:
            state = UsageStepState.MEASURED
        known.append({
            "state": state, "complete": state is UsageStepState.MEASURED and evidence.complete(index, metered),
            "active": bool(metered) or evidence.touched(index), "unmeasured": unmeasured,
        })
    return known


@dataclass(frozen=True)
class _Metering:
    """When one host's metering begins (epoch seconds): its first row, and since when none is missing."""

    first: int
    live: int
    complete: int

    @classmethod
    def of(cls, harness: str, parts: Iterable[LedgerPart]) -> _Metering:
        own = [part for part in parts if part.harness == harness]
        first = min(part.first for part in own)
        # A file is a snapshot, not another live collector. Only when it is all we
        # have (including a device filter) do we use its original measurement time.
        collectors = [part for part in own if not is_imported(part.origin_node)]
        started: dict[str, int] = {}
        for part in collectors or own:
            written = int(part.written.timestamp())
            started[part.origin_node] = min(started.get(part.origin_node, written), written)
        live = max(first, *started.values())
        return cls(first=first, live=live, complete=first if harness in _JOURNALED else live)

    def days(self, clock: LocalClock) -> UsageMetering:
        first, live = clock.day(self.first), clock.day(self.live)
        return UsageMetering(measured_from=first, complete_from=clock.day(self.complete),
                             backfilled_until=live if live > first else None)


class _Evidence:
    """What the metering and the open sessions say about a step's numbers, or lack of them.

    Until a host's metering is complete, a session open over a step may have worked in
    it: the usage is unknown. From then on only a session or dispatch that began or was
    last active in the step speaks against "nothing used", and only by the day: an hour
    is too short for usage that is written when a turn ends.
    """

    def __init__(self, axis: StepAxis, rows: Iterable[OpenRows], metering: dict[str, _Metering]) -> None:
        self.axis, self._metering = axis, metering
        self._open: list[Counter[str]] = [Counter() for _ in axis.steps]
        self._touched: list[Counter[str]] = [Counter() for _ in axis.steps]
        place = {step.key: index for index, step in enumerate(axis.steps)}
        for row in rows:
            # None for an end that is not on the axis: open from before it, or until after it
            begun, ended = place.get(row.first_step), place.get(row.last_step)
            for index in range(begun or 0, len(axis.steps) if ended is None else ended + 1):
                self._open[index][row.harness] += row.count
            for index in {begun, ended} - {None}:
                self._touched[index][row.harness] += row.count

    def touched(self, index: int) -> bool:
        """Whether a session or dispatch began or was last active in the step."""
        return bool(self._touched[index])

    def unmeasured(self, index: int, metered: Collection[str]) -> dict[str, int]:
        """Host -> its sessions and dispatches in the step, for each host without usage there."""
        counts = {}
        for harness, count in self._open[index].items():
            if harness in metered or (harness == _NO_HOST and metered):
                continue  # a row that names no host cannot show that another one is missing
            since = self._metering.get(harness)
            if since is not None and self.axis.steps[index].start >= since.complete:
                count = self._touched[index][harness] if self.axis.grain is UsageSeriesGrain.DAY else 0
            if count:
                counts[harness] = count
        return counts

    def complete(self, index: int, metered: Collection[str]) -> bool:
        """Whether the hosts with usage in the step were metered completely by then."""
        return all(self._metering[harness].complete < self.axis.steps[index].end for harness in metered)
