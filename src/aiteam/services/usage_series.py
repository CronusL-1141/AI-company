"""Usage over time: the ledger by local day or hour (docs/usage-overview-design.md §5).

Three things are put together from what aiteam.storage.usage_series reads:

* the groups (:class:`_Palette`): which models, projects or machines have a colour. One
  list for the last year, whatever the filter or the length asked for, so a model keeps
  its colour in every view; the rest are one group that names its members;
* the numbers of each step, the four layers apart and never summed;
* what a step without a number means (:class:`_Evidence`). No data is not zero: nothing
  was used only where the metering ran and no session shows otherwise.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime

from aiteam.local_steps import LocalClock, StepAxis
from aiteam.storage import usage_series as store
from aiteam.storage.connection import get_session
from aiteam.storage.usage_series import LedgerPart, OpenRows, StepUsage, UsageScope
from aiteam.types import (
    TOKEN_LAYERS,
    USAGE_GROUP_ALL,
    USAGE_GROUP_OTHER,
    USAGE_SERIES_SPANS,
    USAGE_UNASSIGNED,
    HarnessId,
    UsageMetering,
    UsageSeries,
    UsageSeriesBucket,
    UsageSeriesGrain,
    UsageSeriesGroup,
    UsageSeriesGrouping,
    UsageSeriesMember,
    UsageSeriesValue,
    UsageStepState,
)

PALETTE_SIZE = 7
_YEAR_DAYS = max(USAGE_SERIES_SPANS[UsageSeriesGrain.DAY])
# Hosts whose ledger rows are projected from a journal nothing prunes: complete from the
# first row on. A Claude Code transcript is deleted by its host, so what was filled in
# afterwards may lack sessions, and only live metering is complete.
_JOURNALED = frozenset({HarnessId.CODEX.value})
_NO_HOST = ""


@dataclass(frozen=True)
class SeriesQuery:
    grain: UsageSeriesGrain
    span: int
    group_by: UsageSeriesGrouping
    scope: UsageScope


async def usage_series(db_url: str, query: SeriesQuery, *, now: datetime) -> UsageSeries:
    """The last ``span`` local days or hours of usage in scope, split by ``group_by``."""
    clock, at = LocalClock(), int(now.timestamp())
    axis = clock.axis(query.grain, query.span, at)
    a_year_ago = clock.axis(UsageSeriesGrain.DAY, _YEAR_DAYS, at).start
    machine = UsageScope(origin=query.scope.origin)
    async with get_session(db_url) as session:
        parts = await store.ledger_parts(session, a_year_ago)
        usage = await store.step_usage(session, axis, query.group_by, query.scope)
        opened = await store.open_rows(session, axis, query.scope)
        first_agent = await store.first_agent_at(session, machine)
        names = await store.project_names(session, {part.project_id for part in parts if part.project_id})

    on_machine = [part for part in parts if machine.keeps(part.project_id, part.origin_node)]
    in_scope = [part for part in on_machine if query.scope.keeps(part.project_id, part.origin_node)]
    metering = {harness: _Metering.of(harness, on_machine) for harness in sorted({p.harness for p in on_machine})}
    record_starts = [part.first for part in on_machine] + ([int(first_agent.timestamp())] if first_agent else [])
    recorded_from = min(record_starts, default=None)
    last_used = max((part.last for part in in_scope), default=None)
    palette = _Palette(query.group_by, parts, names)
    return UsageSeries(
        grain=query.grain, span=query.span, group_by=query.group_by,
        utc_offset_minutes=clock.offset_at(at) // 60,
        groups=palette.groups(usage),
        buckets=_buckets(palette, usage, _Evidence(axis, opened, metering), recorded_from),
        coverage={harness: since.days(clock) for harness, since in metering.items()},
        recorded_from=None if recorded_from is None else clock.day(recorded_from),
        last_used_at=None if last_used is None else clock.moment(last_used),
        generated_at=now.isoformat(),
    )


# ---------------------------------------------------------------- groups


def _group_value(grouping: UsageSeriesGrouping, part: LedgerPart) -> str | None:
    return {
        UsageSeriesGrouping.MODEL: part.model,
        UsageSeriesGrouping.PROJECT: part.project_id,
        UsageSeriesGrouping.NODE: part.origin_node,
        UsageSeriesGrouping.NONE: None,
    }[grouping]


class _Palette:
    """The groups of one grouping and the seven that have a colour.

    The seven with the most requests over the last year, numbered in the order they were
    first used, so a newcomer takes the next number instead of renumbering the others.
    """

    def __init__(self, grouping: UsageSeriesGrouping, parts: Iterable[LedgerPart], names: dict[str, str]) -> None:
        self._grouping, self._names = grouping, names
        requests: Counter[str] = Counter()
        first_used: dict[str, int] = {}
        for part in parts:
            group = self._identify(part.harness, _group_value(grouping, part))
            if part.recent_first is None or group.key in (USAGE_UNASSIGNED, USAGE_GROUP_ALL):
                continue
            requests[group.key] += part.recent_requests
            first_used[group.key] = min(first_used.get(group.key, part.recent_first), part.recent_first)
        largest = sorted(requests, key=lambda key: (-requests[key], key))[:PALETTE_SIZE]
        ordered = sorted(largest, key=lambda key: (first_used[key], key))
        self._colors = {key: place for place, key in enumerate(ordered, 1)}

    def _identify(self, harness: str, value: str | None) -> UsageSeriesGroup:
        """The group a row belongs to, before the small ones are folded together."""
        match self._grouping:
            case UsageSeriesGrouping.MODEL:
                return UsageSeriesGroup(key=f"{harness}:{value}", label=value or None, harness=harness)
            case UsageSeriesGrouping.PROJECT if value is None:
                return UsageSeriesGroup(key=USAGE_UNASSIGNED)
            case UsageSeriesGrouping.PROJECT:
                return UsageSeriesGroup(key=value, label=self._names.get(value))
            case UsageSeriesGrouping.NODE:
                return UsageSeriesGroup(key=f"node:{value}", label=value or None)
            case _:
                return UsageSeriesGroup(key=USAGE_GROUP_ALL)

    def _folded(self, key: str) -> bool:
        return key not in self._colors and key not in (USAGE_UNASSIGNED, USAGE_GROUP_ALL)

    def key(self, row: StepUsage) -> str:
        """The key a row's numbers are shown under."""
        key = self._identify(row.harness, row.group).key
        return USAGE_GROUP_OTHER if self._folded(key) else key

    def groups(self, usage: Iterable[StepUsage]) -> list[UsageSeriesGroup]:
        """The groups these rows are shown under: by colour, then the ones without."""
        found: dict[str, UsageSeriesGroup] = {}
        folded: dict[str, UsageSeriesGroup] = {}
        requests: Counter[str] = Counter()
        for row in usage:
            group = self._identify(row.harness, row.group)
            requests[group.key] += row.requests
            (folded if self._folded(group.key) else found)[group.key] = group
        shown = [group.model_copy(update={"color": self._colors.get(key)}) for key, group in found.items()]
        if folded:
            shown.append(UsageSeriesGroup(key=USAGE_GROUP_OTHER, members=[
                UsageSeriesMember(key=key, label=folded[key].label, harness=folded[key].harness, requests=count)
                for key, count in requests.most_common() if key in folded
            ]))
        return sorted(shown, key=lambda group: (group.color or math.inf, group.key))


# ---------------------------------------------------------------- steps


def _step_values(palette: _Palette, usage: Iterable[StepUsage]) -> dict[int, dict[str, UsageSeriesValue]]:
    """Step key -> group key -> its numbers."""
    values: dict[int, dict[str, UsageSeriesValue]] = defaultdict(dict)
    for row in usage:
        step, key = values[row.step], palette.key(row)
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
        # Several machines: complete once the last of them meters live.
        started: dict[str, int] = {}
        for part in own:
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
            begun, ended = place.get(row.first_step), place.get(row.last_step, len(axis.steps) - 1)
            for index in range(begun or 0, ended + 1):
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
    palette: _Palette, usage: list[StepUsage], evidence: _Evidence, recorded_from: int | None,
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
