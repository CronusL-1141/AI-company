"""SQL reads behind usage over time (aiteam.services.usage_series), and the steps and scope its costs share.

Everything is grouped in SQL, in one scan per question: what the whole ledger holds
(:func:`ledger_parts`), what each step of an axis used (:func:`step_usage`) and which
sessions were open when (:func:`open_rows`). What comes back is hundreds of rows however
many the tables hold, so the event loop never folds a ledger.

A step is a local day or hour. Its key is computed here from the axis's clock offsets and
matches ``Step.key`` (aiteam.local_steps).
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime
from typing import Any, NamedTuple

from sqlalchemy import ColumnElement, Integer, case, cast, func, literal, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from aiteam.clock import from_timestamp
from aiteam.local_steps import DAY, HOUR, StepAxis
from aiteam.storage.models import AgentModel, ProjectModel, UsageImportModel, UsageTimeBucketModel
from aiteam.storage.partition import IMPORT_PREFIX, import_origin, imported
from aiteam.types import TOKEN_LAYERS, USAGE_UNASSIGNED, UsageScope, UsageSeriesGrain, UsageSeriesGrouping

_Bucket = UsageTimeBucketModel


def _project():
    """Keep original IDs on disk so a choice can be changed even after combining projects."""
    assignments = func.json_each(UsageImportModel.projects).table_valued("key", "value", joins_implicitly=True)
    mapped = (
        select(func.json_extract(assignments.c.value, "$.scope_id"))
        .select_from(UsageImportModel, assignments)
        .where(UsageImportModel.computer_id == func.substr(_Bucket.origin_node, len(IMPORT_PREFIX) + 1),
               assignments.c.key == _Bucket.project_id)
        .correlate(_Bucket).scalar_subquery()
    )
    return case((imported(_Bucket.origin_node), func.coalesce(mapped, _Bucket.project_id)), else_=_Bucket.project_id)


PROJECT = _project()
GROUP_COLUMNS: dict[UsageSeriesGrouping, ColumnElement[Any]] = {
    UsageSeriesGrouping.MODEL: _Bucket.model,
    UsageSeriesGrouping.PROJECT: PROJECT,
    UsageSeriesGrouping.NODE: _Bucket.origin_node,
    UsageSeriesGrouping.NONE: literal(None),
}


class LedgerPart(NamedTuple):
    """The ledger's rows of one host, model, project and machine, summed up.

    ``recent_*`` count from the instant asked about; ``written`` is when the first of the
    rows was stored.
    """

    harness: str
    model: str
    project_id: str | None
    origin_node: str
    recent_requests: int
    recent_first: int | None
    first: int
    last: int
    written: datetime


class StepUsage(NamedTuple):
    """One group's usage in one step, of one host; ``layers`` in TOKEN_LAYERS order."""

    step: int
    harness: str
    group: str | None
    layers: tuple[int | None, ...]
    requests: int


class OpenRows(NamedTuple):
    """How many agents rows (sessions and dispatches) of a host span these steps, both ends included."""

    harness: str
    first_step: int
    last_step: int
    count: int


def step_key(axis: StepAxis, at: ColumnElement[int]) -> ColumnElement[int]:
    """The key of the local day or hour an epoch second falls in."""
    changes = list(zip(axis.spans, axis.spans[1:], strict=False))
    last = axis.spans[-1]

    def in_force(field: str) -> ColumnElement[int]:
        if not changes:
            return literal(getattr(last, field), Integer)
        return case(*((at < after.start, getattr(span, field)) for span, after in changes), else_=getattr(last, field))

    wall = at + in_force("offset")
    if axis.grain is UsageSeriesGrain.DAY:
        return wall // DAY
    return func.max(in_force("start"), at - wall % HOUR, type_=Integer)


def in_scope(scope: UsageScope, project: Any, origin: Any, harness: Any) -> ColumnElement[bool]:
    """A condition keeping the scope's rows, given the columns that name their project, machine and host.

    The same choice as ``UsageScope.keeps``. A row that names no host is none of a chosen one's.
    """
    condition = true()
    if scope.project is not None:
        condition &= project.is_(None) if scope.project == USAGE_UNASSIGNED else project == scope.project
    if scope.origin is not None:
        condition &= origin == scope.origin
    if scope.harness is not None:
        condition &= harness == scope.harness
    return condition


async def ledger_parts(session: AsyncSession, recent_from: int) -> list[LedgerPart]:
    """The whole ledger by host, model, project and machine, whatever the scope."""
    recent = _Bucket.bucket_epoch >= recent_from
    rows = await session.execute(
        select(
            _Bucket.harness, _Bucket.model, PROJECT, _Bucket.origin_node,
            func.sum(case((recent, _Bucket.requests), else_=0)),
            func.min(case((recent, _Bucket.bucket_epoch))),
            func.min(_Bucket.bucket_epoch), func.max(_Bucket.bucket_epoch), func.min(_Bucket.measured_at),
        ).group_by(_Bucket.harness, _Bucket.model, PROJECT, _Bucket.origin_node)
    )
    return [LedgerPart(*row) for row in rows]


async def step_usage(
    session: AsyncSession, axis: StepAxis, grouping: UsageSeriesGrouping, scope: UsageScope,
) -> list[StepUsage]:
    """What each step used, by host and group."""
    step, group = step_key(axis, _Bucket.bucket_epoch), GROUP_COLUMNS[grouping]
    rows = await session.execute(
        select(step, _Bucket.harness, group, func.sum(_Bucket.requests),
               *(func.sum(getattr(_Bucket, layer)) for layer in TOKEN_LAYERS))
        .where(_Bucket.bucket_epoch >= axis.start, _Bucket.bucket_epoch < axis.end,
               in_scope(scope, PROJECT, _Bucket.origin_node, _Bucket.harness))
        .group_by(step, _Bucket.harness, group)
    )
    return [StepUsage(key, harness, value, tuple(layers), requests) for key, harness, value, requests, *layers in rows]


async def open_rows(session: AsyncSession, axis: StepAxis, scope: UsageScope) -> list[OpenRows]:
    """Sessions and dispatches still active on the axis, by host and the steps they span.

    Rows excluded from attribution (empty resume shells, second rows of one transcript)
    stand for no work of their own and are left out.
    """
    last_active = func.max(AgentModel.created_at, func.coalesce(AgentModel.last_active_at, AgentModel.created_at))
    first, last = (
        step_key(axis, cast(func.strftime("%s", moment), Integer)) for moment in (AgentModel.created_at, last_active)
    )
    harness = func.coalesce(AgentModel.harness, "")
    rows = await session.execute(
        select(harness, first, last, func.count())
        .where(AgentModel.attribution_exclusion.is_(None),
               AgentModel.created_at < from_timestamp(axis.end),
               func.coalesce(AgentModel.last_active_at, AgentModel.created_at) >= from_timestamp(axis.start),
               in_scope(scope, AgentModel.project_id, AgentModel.origin_node, AgentModel.harness))
        .group_by(harness, first, last)
    )
    return [OpenRows(*row) for row in rows]


async def first_agent_at(session: AsyncSession, scope: UsageScope) -> datetime | None:
    """When the first session or dispatch in scope was recorded."""
    return await session.scalar(
        select(func.min(AgentModel.created_at))
        .where(in_scope(scope, AgentModel.project_id, AgentModel.origin_node, AgentModel.harness))
    )


async def imported_machines(session: AsyncSession) -> dict[str, UsageImportModel]:
    """Labels and original catalog metadata travel with the file and stay local."""
    computers = await session.scalars(select(UsageImportModel).order_by(UsageImportModel.computer_id))
    return {import_origin(c.computer_id): c for c in computers}


async def project_names(session: AsyncSession, project_ids: Collection[str]) -> dict[str, str]:
    """Names of these projects; one that no longer exists is missing."""
    rows = await session.execute(select(ProjectModel.id, ProjectModel.name).where(ProjectModel.id.in_(project_ids)))
    return dict(rows.tuples().all())
