"""Read the exportable partition of the two usage ledgers in one database snapshot."""

from __future__ import annotations

from asyncio import to_thread
from collections.abc import AsyncIterator

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from aiteam.services.claude_tariff import first_catalog as claude_first_catalog
from aiteam.services.usage_coverage import LEADER_ROLE
from aiteam.storage.codex_usage_charges import pending_count
from aiteam.storage.models import (
    AgentModel,
    PricingCatalogPeriodModel,
    PricingUsageBucketModel,
    ProjectModel,
    SyncIntakeModel,
    UsageTimeBucketModel,
)
from aiteam.storage.partition import imported, within
from aiteam.storage.pricing_usage_buckets import SAME_CELL
from aiteam.sync import context
from aiteam.types import TOKEN_LAYERS, HarnessId, PricingUsageTransferRow

_Usage, _Price = UsageTimeBucketModel, PricingUsageBucketModel
_NATIVE = ~imported(_Usage.origin_node)


def _measured_here():
    origins = context.own_origins()
    if origins is not None:
        return within(_Usage.origin_node, origins) & _NATIVE
    # A former center can hold an edge's baseline under the empty origin too.
    edge_baseline = select(SyncIntakeModel.node).where(SyncIntakeModel.baseline_owner).exists()
    return (_Usage.origin_node == "") & ~edge_baseline


_AGENT_JOIN = and_(_Usage.harness == HarnessId.CLAUDE_CODE.value, AgentModel.id == _Usage.source_id)
_PORTABLE = or_(
    and_(_Usage.harness == HarnessId.CODEX.value, func.trim(_Usage.source_id) != ""),
    and_(
        _Usage.harness == HarnessId.CLAUDE_CODE.value,
        func.trim(func.coalesce(AgentModel.session_id, "")) != "",
        or_(AgentModel.role == LEADER_ROLE, func.trim(func.coalesce(AgentModel.cc_tool_use_id, "")) != ""),
    ),
)


async def export_metadata(session: AsyncSession) -> dict:
    """Pin metadata and usage to one SQLite snapshot, including the pricing backlog."""
    await session.execute(text("BEGIN"))
    local = _measured_here()
    project_ids = (
        select(_Usage.project_id).outerjoin(AgentModel, _AGENT_JOIN)
        .where(local, _PORTABLE, _Usage.project_id.is_not(None)).distinct().subquery()
    )
    omitted_rows = local & ~_PORTABLE
    if context.own_origins() is None:
        # Leaving clears the local node identity. Count unresolved origins, excluding known incoming rows.
        incoming_nodes = select(SyncIntakeModel.node)
        omitted_rows |= _NATIVE & ~local & _Usage.origin_node.not_in(incoming_nodes)
    omitted = await session.scalar(
        select(func.sum(_Usage.requests)).outerjoin(AgentModel, _AGENT_JOIN)
        .where(omitted_rows)
    )
    projects = await session.execute(
        select(project_ids.c.project_id, ProjectModel.name)
        .outerjoin(ProjectModel, ProjectModel.id == project_ids.c.project_id)
        .order_by(project_ids.c.project_id)
    )
    first = (await session.execute(
        select(PricingCatalogPeriodModel.version, PricingCatalogPeriodModel.in_use_from)
        .order_by(PricingCatalogPeriodModel.in_use_from).limit(1)
    )).first()
    return {
        "projects": [{"id": key, "name": name or key} for key, name in projects],
        "first_catalog": {"version": first.version, "in_use_from": first.in_use_from.isoformat()} if first else None,
        "claude_first_catalog": await to_thread(claude_first_catalog),
        "pending_requests": await pending_count(session),
        "omitted_requests": omitted or 0,
    }


async def export_rows(session: AsyncSession, projects: list[dict[str, str]]) -> AsyncIterator[PricingUsageTransferRow]:
    """Select only portable fields. A stored local agent UUID is not a host session ID."""
    numbers = {p["id"]: i for i, p in enumerate(projects)}
    # The ledgers already carry the owning thread selected by codex_usage_rules.
    query = (
        select(_Usage.harness, _Usage.source_id, AgentModel.session_id, AgentModel.role, AgentModel.cc_tool_use_id,
               _Usage.bucket_epoch, _Usage.model, _Usage.service_tier, *(getattr(_Usage, k) for k in TOKEN_LAYERS),
               _Usage.requests, _Price.amount_pico_usd, _Price.priced_requests, _Price.assumed_tier_requests,
               _Usage.project_id, _Usage.measured_at)
        .select_from(_Usage).outerjoin(_Price, SAME_CELL)
        .outerjoin(AgentModel, _AGENT_JOIN)
        .where(_measured_here(), _PORTABLE)
        .order_by(_Usage.source_id, _Usage.bucket_epoch, _Usage.model, _Usage.service_tier)
        .execution_options(yield_per=5000)
    )
    async for harness, source, session_id, role, cc_id, *facts, project, measured in await session.stream(query):
        if harness == HarnessId.CODEX.value:
            session_id, agent_id = source, None
        else:
            agent_id = None if role == LEADER_ROLE else cc_id
        values = (harness, session_id, agent_id, *facts, numbers.get(project), measured.isoformat())
        named = dict(zip(PricingUsageTransferRow.model_fields, values, strict=True))
        yield PricingUsageTransferRow.model_validate(named)
