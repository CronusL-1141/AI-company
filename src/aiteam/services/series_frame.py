"""What the series over time have in common: the steps asked for, and the groups usage is split into.

Usage (aiteam.services.usage_series) and what it costs (aiteam.services.pricing_usage_series)
are two answers on one set of steps and group keys, so a reader can put them side by side.

The groups are :class:`Palette`'s: which models, projects or machines have a colour. One
list for the year up to now, whatever the filter or the steps asked for, so a model keeps
its colour in every view; the rest are one group that names its members, or, in a query
that does not fold, a group each without a colour. So is a model last used over a year ago,
in a range of days as old as that.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from aiteam.local_steps import LocalClock, StepAxis
from aiteam.storage import usage_series as store
from aiteam.storage.models import UsageImportModel
from aiteam.storage.usage_series import LedgerPart, StepUsage
from aiteam.types import (
    USAGE_GROUP_ALL,
    USAGE_GROUP_OTHER,
    USAGE_SERIES_SPANS,
    USAGE_UNASSIGNED,
    SeriesQuery,
    UsageSeriesGrain,
    UsageSeriesGroup,
    UsageSeriesGrouping,
    UsageSeriesMember,
)

PALETTE_SIZE = 7
_YEAR_DAYS = max(USAGE_SERIES_SPANS[UsageSeriesGrain.DAY])


@dataclass(frozen=True)
class SeriesFrame:
    """The steps of one query on this machine's clock, the whole ledger in parts, and its groups."""

    clock: LocalClock
    axis: StepAxis
    parts: list[LedgerPart]
    palette: Palette
    computers: dict[str, UsageImportModel]


async def read_frame(session: AsyncSession, query: SeriesQuery, *, now: datetime) -> SeriesFrame:
    clock, at = LocalClock(), int(now.timestamp())
    parts = await store.ledger_parts(session, clock.axis(UsageSeriesGrain.DAY, _YEAR_DAYS, at).start)
    computers = await store.imported_machines(session)
    names: dict[str, str] = {}
    if query.group_by == UsageSeriesGrouping.NODE:
        names = {key: computer.name for key, computer in computers.items()}
    elif query.group_by == UsageSeriesGrouping.PROJECT:
        names = await store.project_names(session, {part.project_id for part in parts if part.project_id})
        for computer in computers.values():
            for project in computer.projects.values():
                if project["project_id"] is None:
                    names.setdefault(project["scope_id"], f"{project['name']}（{computer.name}）")
    return SeriesFrame(clock, clock.axis(query.grain, query.span, at), parts,
                       Palette(query.group_by, parts, names, fold=query.fold), computers)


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

    def __init__(
        self, grouping: UsageSeriesGrouping, parts: Iterable[LedgerPart], names: dict[str, str], *, fold: bool,
    ) -> None:
        self._grouping, self._names, self._fold = grouping, names, fold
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
                return UsageSeriesGroup(key=model_key(harness, value), label=value or None, harness=harness)
            case UsageSeriesGrouping.PROJECT if value is None:
                return UsageSeriesGroup(key=USAGE_UNASSIGNED)
            case UsageSeriesGrouping.PROJECT:
                return UsageSeriesGroup(key=value, label=self._names.get(value))
            case UsageSeriesGrouping.NODE:
                return UsageSeriesGroup(key=f"node:{value}", label=self._names.get(value, value) or None)
            case _:
                return UsageSeriesGroup(key=USAGE_GROUP_ALL)

    def _folded(self, key: str) -> bool:
        return self._fold and key not in self._colors and key not in (USAGE_UNASSIGNED, USAGE_GROUP_ALL)

    def key(self, harness: str, value: str | None) -> str:
        """The key under which the numbers of one host's model, project or machine are shown."""
        key = self._identify(harness, value).key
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
