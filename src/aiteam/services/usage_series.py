"""Usage over time: the ledger by local day or hour (docs/usage-overview-design.md §5).

Two things are put on the steps and groups every series shares (aiteam.services.series_frame):

* the numbers of each step, the four layers apart and never summed;
* what a step without a number means (:class:`_Evidence`). No data is not zero: nothing
  was used only where the metering ran and no session shows otherwise.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime

from aiteam.local_steps import LocalClock, StepAxis
from aiteam.services.series_frame import Palette, read_frame
from aiteam.storage import usage_series as store
from aiteam.storage.connection import get_session
from aiteam.storage.partition import is_imported
from aiteam.storage.usage_series import LedgerPart, OpenRows, StepUsage
from aiteam.types import (
    TOKEN_LAYERS,
    HarnessId,
    SeriesQuery,
    UsageMetering,
    UsageScope,
    UsageSeries,
    UsageSeriesBucket,
    UsageSeriesGrain,
    UsageSeriesValue,
    UsageStepState,
)

# Hosts whose ledger rows are projected from a journal nothing prunes: complete from the
# first row on. A Claude Code transcript is deleted by its host, so what was filled in
# afterwards may lack sessions, and only live metering is complete.
_JOURNALED = frozenset({HarnessId.CODEX.value})
_NO_HOST = ""


async def usage_series(db_url: str, query: SeriesQuery, *, now: datetime) -> UsageSeries:
    """The usage in scope of each step asked for, split by ``group_by``."""
    machine = UsageScope(origin=query.scope.origin)
    async with get_session(db_url) as session:
        frame = await read_frame(session, query, now=now)
        usage = await store.step_usage(session, frame.axis, query.group_by, query.scope)
        opened = await store.open_rows(session, frame.axis, query.scope)
        first_agent = await store.first_agent_at(session, machine)

    clock, axis, palette = frame.clock, frame.axis, frame.palette
    on_machine = [part for part in frame.parts if machine.keeps(part.project_id, part.origin_node, part.harness)]
    in_scope = [part for part in on_machine if query.scope.keeps(part.project_id, part.origin_node, part.harness)]
    metering = {harness: _Metering.of(harness, on_machine) for harness in sorted({p.harness for p in on_machine})}
    record_starts = [part.first for part in on_machine] + ([int(first_agent.timestamp())] if first_agent else [])
    recorded_from = min(record_starts, default=None)
    last_used = max((part.last for part in in_scope), default=None)
    return UsageSeries(
        grain=query.grain, span=len(axis.steps), group_by=query.group_by,
        utc_offset_minutes=clock.offset_at(int(now.timestamp())) // 60,
        groups=palette.groups(usage),
        buckets=_buckets(palette, usage, _Evidence(axis, opened, metering), recorded_from),
        coverage={harness: since.days(clock) for harness, since in metering.items()},
        recorded_from=None if recorded_from is None else clock.day(recorded_from),
        last_used_at=None if last_used is None else clock.moment(last_used),
        generated_at=now.isoformat(),
    )


# ---------------------------------------------------------------- steps


def _step_values(palette: Palette, usage: Iterable[StepUsage]) -> dict[int, dict[str, UsageSeriesValue]]:
    """Step key -> group key -> its numbers."""
    values: dict[int, dict[str, UsageSeriesValue]] = defaultdict(dict)
    for row in usage:
        step, key = values[row.step], palette.key(row.harness, row.group)
        added = UsageSeriesValue(**dict(zip(TOKEN_LAYERS, row.layers, strict=True)), requests=row.requests)
        step[key] = _sum(step[key], added) if key in step else added
    return values


def _sum(one: UsageSeriesValue, other: UsageSeriesValue) -> UsageSeriesValue:
    """Layer by layer; a layer only one of them measured is what that one measured."""
    def layer(name: str) -> int | None:
        known = [value for value in (getattr(one, name), getattr(other, name)) if value is not None]
        return sum(known) if known else None

    return UsageSeriesValue(**{name: layer(name) for name in TOKEN_LAYERS}, requests=one.requests + other.requests)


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


def _buckets(
    palette: Palette, usage: list[StepUsage], evidence: _Evidence, recorded_from: int | None,
) -> list[UsageSeriesBucket]:
    values = _step_values(palette, usage)
    hosts: dict[int, set[str]] = defaultdict(set)
    for row in usage:
        hosts[row.step].add(row.harness)
    buckets = []
    for index, step in enumerate(evidence.axis.steps):
        used, metered = values.get(step.key, {}), hosts.get(step.key, set())
        unmeasured = evidence.unmeasured(index, metered)
        if recorded_from is None or step.end <= recorded_from:
            state = UsageStepState.NO_RECORD
        elif unmeasured:
            state = UsageStepState.PARTIAL if used else UsageStepState.UNMEASURED
        else:
            state = UsageStepState.MEASURED
        buckets.append(UsageSeriesBucket(
            start=step.label, state=state,
            complete=state is UsageStepState.MEASURED and evidence.complete(index, metered),
            active=bool(used) or evidence.touched(index), values=used, unmeasured=unmeasured,
        ))
    return buckets
