"""What the series over time have in common: the ledger they read, and the groups usage is split into.

Usage (aiteam.services.usage_series) and what it costs (aiteam.services.pricing_usage_series)
are two answers on one set of steps and group keys, so a reader can put them side by side.

The groups are :class:`Palette`'s: which models, projects or machines have a colour. One
list for the year up to now, whatever the filter or the steps asked for, so a model keeps
its colour in every view; the rest are one group that names its members, or, in a series
that does not fold, a group each without a colour. So is a model last used over a year ago,
in a range of days as old as that. :class:`GroupedSteps` puts the rows read for an axis
into them.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from aiteam.local_steps import LocalClock, StepAxis
from aiteam.storage import usage_series as store
from aiteam.storage.models import UsageImportModel
from aiteam.storage.pricing_usage_series import StepAmount
from aiteam.storage.usage_series import LedgerPart, StepUsage
from aiteam.types import (
    USAGE_GROUP_ALL,
    USAGE_GROUP_OTHER,
    USAGE_SERIES_SPANS,
    USAGE_UNASSIGNED,
    DayRange,
    UsageScope,
    UsageSeriesGrain,
    UsageSeriesGroup,
    UsageSeriesGrouping,
    UsageSeriesMember,
)

Sums = tuple[int | None, ...]  # of several columns; null where no row had a number

PALETTE_SIZE = 7
YEAR_DAYS = max(USAGE_SERIES_SPANS[UsageSeriesGrain.DAY])


@dataclass(frozen=True)
class Ledger:
    """The whole ledger in parts, whatever is asked of it, as this machine's clock has it at ``now``."""

    clock: LocalClock
    now: int
    parts: list[LedgerPart]
    computers: dict[str, UsageImportModel]
    names: dict[UsageSeriesGrouping, dict[str, str]]

    def palette(self, grouping: UsageSeriesGrouping) -> Palette:
        return Palette(grouping, self.parts, self.names.get(grouping, {}))

    def of_machine(self, origin: str | None) -> list[LedgerPart]:
        """The parts of one machine; None: of all."""
        return [part for part in self.parts if origin in (None, part.origin_node)]


async def read_ledger(session: AsyncSession, groupings: Collection[UsageSeriesGrouping], *, now: datetime) -> Ledger:
    """``groupings``: those whose groups need their names."""
    clock, at = LocalClock(), int(now.timestamp())
    year = clock.last_days(YEAR_DAYS, at)
    since = clock.axis_of(DayRange(year.first, year.first), UsageSeriesGrain.DAY).start
    parts = await store.ledger_parts(session, since)
    computers = await store.imported_machines(session)
    names: dict[UsageSeriesGrouping, dict[str, str]] = {}
    if UsageSeriesGrouping.NODE in groupings:
        names[UsageSeriesGrouping.NODE] = {key: computer.name for key, computer in computers.items()}
    if UsageSeriesGrouping.PROJECT in groupings:
        names[UsageSeriesGrouping.PROJECT] = await _project_names(session, parts, computers.values())
    return Ledger(clock, at, parts, computers, names)


async def _project_names(
    session: AsyncSession, parts: Iterable[LedgerPart], computers: Iterable[UsageImportModel],
) -> dict[str, str]:
    names = await store.project_names(session, {part.project_id for part in parts if part.project_id})
    for computer in computers:
        for project in computer.projects.values():
            if project["project_id"] is None:
                names.setdefault(project["scope_id"], f"{project['name']}（{computer.name}）")
    return names


async def recorded_from(session: AsyncSession, ledger: Ledger, origin: str | None) -> int | None:
    """When the records of a machine (None: of all) begin: its first usage, session or dispatch."""
    starts = [part.first for part in ledger.of_machine(origin)]
    if first_agent := await store.first_agent_at(session, UsageScope(origin=origin)):
        starts.append(int(first_agent.timestamp()))
    return min(starts, default=None)


def model_key(harness: str, model: str) -> str:
    """What a host's model is called among the groups: one model under two hosts is two."""
    return f"{harness}:{model}"


def _group_value(grouping: UsageSeriesGrouping, part: LedgerPart) -> str | None:
    return {
        UsageSeriesGrouping.MODEL: part.model,
        UsageSeriesGrouping.PROJECT: part.project_id,
        UsageSeriesGrouping.NODE: part.origin_node,
        UsageSeriesGrouping.NONE: None,
    }[grouping]


class Palette:
    """The groups of one grouping and the seven that have a colour.

    The seven with the most requests over the last year, numbered in the order they were
    first used, so a newcomer takes the next number instead of renumbering the others.
    """

    def __init__(self, grouping: UsageSeriesGrouping, parts: Iterable[LedgerPart], names: dict[str, str]) -> None:
        self._grouping, self._names = grouping, names
        self._groups: dict[str, UsageSeriesGroup] = {}
        self._keys: dict[tuple[str, str | None], str] = {}
        requests: Counter[str] = Counter()
        first_used: dict[str, int] = {}
        for part in parts:
            key = self.key(part.harness, _group_value(grouping, part))
            if part.recent_first is None or key in (USAGE_UNASSIGNED, USAGE_GROUP_ALL):
                continue
            requests[key] += part.recent_requests
            first_used[key] = min(first_used.get(key, part.recent_first), part.recent_first)
        largest = sorted(requests, key=lambda key: (-requests[key], key))[:PALETTE_SIZE]
        ordered = sorted(largest, key=lambda key: (first_used[key], key))
        self._colors = {key: place for place, key in enumerate(ordered, 1)}

    def key(self, harness: str, value: str | None) -> str:
        """The key of the group one host's model, project or machine is, before the small ones are folded."""
        who = (harness, value)
        if who not in self._keys:
            group = self._identify(harness, value)
            self._keys[who], self._groups[group.key] = group.key, group
        return self._keys[who]

    def _identify(self, harness: str, value: str | None) -> UsageSeriesGroup:
        match self._grouping:
            case UsageSeriesGrouping.MODEL:
                return UsageSeriesGroup(key=model_key(harness, value), label=value or None, harness=harness)
            case UsageSeriesGrouping.PROJECT if value is None:
                return UsageSeriesGroup(key=USAGE_UNASSIGNED)
            case UsageSeriesGrouping.PROJECT:
                return UsageSeriesGroup(key=value, label=self._names.get(value))
            case UsageSeriesGrouping.NODE:
                return UsageSeriesGroup(key=f"node:{value}", label=self._names.get(value, value) or None)
            case _:
                return UsageSeriesGroup(key=USAGE_GROUP_ALL)

    def _small(self, keys: Iterable[str]) -> list[str]:
        return [key for key in keys if key not in self._colors and key not in (USAGE_UNASSIGNED, USAGE_GROUP_ALL)]

    def folded(self, sums: dict[str, Sums]) -> dict[str, Sums]:
        """A step's sums by group, with those of the small ones in one, where the first of them was."""
        small = self._small(sums)
        if not small:
            return sums
        shown: dict[str, Sums] = {}
        for key, own in sums.items():
            place = USAGE_GROUP_OTHER if key in small else key
            shown[place] = _add(shown[place], own) if place in shown else own
        return shown

    def groups(self, requests: Counter[str], *, fold: bool) -> list[UsageSeriesGroup]:
        """The groups with these requests: by colour, then the ones without."""
        small = self._small(key for key, _ in requests.most_common()) if fold else []
        shown = [self._groups[key].model_copy(update={"color": self._colors.get(key)})
                 for key in requests.keys() - small]
        if small:
            shown.append(UsageSeriesGroup(key=USAGE_GROUP_OTHER, members=[
                UsageSeriesMember(key=key, label=self._groups[key].label, harness=self._groups[key].harness,
                                  requests=requests[key]) for key in small
            ]))
        return sorted(shown, key=lambda group: (group.color or math.inf, group.key))


class GroupedSteps:
    """What was read for an axis, summed up by step and group: ``sums[i]`` are those of its step ``i`` by group key."""

    def __init__(self, axis: StepAxis, palette: Palette, rows: Iterable[StepUsage | StepAmount], place: int) -> None:
        """``place``: where the groups of ``palette`` are in a row's."""
        self.palette = palette
        steps: dict[int, dict[str, Sums]] = {step.key: {} for step in axis.steps}
        for row in rows:
            sums, key = steps[row.step], palette.key(row.harness, row.groups[place])
            sums[key] = _add(sums[key], row.sums) if key in sums else row.sums
        self.sums = list(steps.values())

    def shown(self, index: int, *, fold: bool) -> dict[str, Sums]:
        return self.palette.folded(self.sums[index]) if fold else self.sums[index]


def _add(one: Sums, other: Sums) -> Sums:
    """Number by number: one that is null on one side only is what the other has."""
    return tuple([b if a is None else a if b is None else a + b for a, b in zip(one, other, strict=True)])
