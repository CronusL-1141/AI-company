"""Measured quarters replace matching imports in both ledgers."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from itertools import batched

from sqlalchemy import Select, delete, or_, select, tuple_, union
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection

from aiteam.storage.models import AgentModel, PricingUsageBucketModel, UsageSourceAliasModel, UsageTimeBucketModel
from aiteam.storage.partition import Origins, claude_agent_source, imported, within
from aiteam.types import HarnessId

_LEDGERS = (UsageTimeBucketModel.__table__, PricingUsageBucketModel.__table__)
USAGE_LEDGER_TABLES = frozenset(table.name for table in _LEDGERS)
_Alias = UsageSourceAliasModel


def portable_claude_source(
    conn: Connection, source_id: str, *, origins: Origins = None,
    batch_source: str | None = None, sync_origin: str | None = None,
) -> str | None:
    """Prefer a real agent, then the incoming batch, then the center's durable alias."""
    agent = conn.execute(select(
        AgentModel.session_id, AgentModel.role, AgentModel.cc_tool_use_id,
    ).where(AgentModel.id == source_id, within(AgentModel.origin_node, origins), _claude_or_legacy())).one_or_none()
    portable = claude_agent_source(*agent) if agent else None
    if portable or batch_source:
        return portable or batch_source
    if sync_origin is None:
        return None
    return _recorded_source(conn, sync_origin, source_id)


def _recorded_source(conn: Connection, origin: str, source_id: str) -> str | None:
    return conn.scalar(select(_Alias.portable_source).where(
        _Alias.upload_node == origin, _Alias.source_id == source_id,
    ))


def recorded_claude_aliases(conn: Connection, portable_sources: Iterable[str]) -> dict[str, set[str]]:
    """Previously confirmed source IDs keyed by their portable transcript IDs."""
    aliases: dict[str, set[str]] = defaultdict(set)
    for batch in batched(portable_sources, 400):
        for portable, source in conn.execute(select(_Alias.portable_source, _Alias.source_id).where(
            _Alias.portable_source.in_(batch),
        )):
            aliases[portable].add(source)
    return dict(aliases)


def remember_claude_member_conflict(
    conn: Connection, *, origin: str, source_id: str, cc_agent_id: str, portable_source: str,
) -> bool:
    """Confirm the alias, returning whether this is the source's first known identity."""
    holder = conn.execute(select(
        AgentModel.session_id, AgentModel.role, AgentModel.cc_tool_use_id,
    ).where(AgentModel.cc_tool_use_id == cc_agent_id, _claude_or_legacy())).one_or_none()
    if holder is None or claude_agent_source(*holder) != portable_source:
        retire_claude_alias(conn, origin=origin, source_id=source_id, portable_source=portable_source)
        return False
    previous = _recorded_source(conn, origin, source_id)
    if previous == portable_source:
        return False
    statement = insert(_Alias).values(upload_node=origin, source_id=source_id, portable_source=portable_source)
    conn.execute(statement.on_conflict_do_update(
        index_elements=[_Alias.upload_node, _Alias.source_id],
        set_={"portable_source": statement.excluded.portable_source},
    ))
    return previous is None


def retire_claude_alias(conn: Connection, *, origin: str, source_id: str, portable_source: str | None) -> bool:
    """Drop a contradictory alias if there is one, keeping a matching alias for history."""
    return conn.execute(delete(_Alias).where(
        _Alias.upload_node == origin, _Alias.source_id == source_id,
        _Alias.portable_source.is_distinct_from(portable_source),
    )).rowcount > 0


def claude_aliases(conn: Connection, source_id: str, portable_source: str | None) -> set[str]:
    """Get database and portable source IDs for the same transcript."""
    if portable_source is None:
        return {source_id}
    session_id = portable_source.split(":", 2)[1]
    agents = conn.execute(select(
        AgentModel.id, AgentModel.session_id, AgentModel.role, AgentModel.cc_tool_use_id,
    ).where(AgentModel.session_id == session_id, _claude_or_legacy()))
    known = {source_id, portable_source} | {
        agent_id for agent_id, *identity in agents if claude_agent_source(*identity) == portable_source
    }
    return known | recorded_claude_aliases(conn, [portable_source]).get(portable_source, set())


def _claude_or_legacy():
    return or_(AgentModel.harness == HarnessId.CLAUDE_CODE.value, AgentModel.harness.is_(None))


def displace_recognized_quarters(
    conn: Connection, *, source_id: str, portable_source: str, origins: tuple[str, ...],
) -> None:
    """Reconcile measurements received before their Claude agent identity."""
    usage, pricing = _LEDGERS
    epochs = conn.scalars(union(
        select(usage.c.bucket_epoch).where(
            usage.c.source_id == source_id, within(usage.c.origin_node, origins),
            usage.c.harness == HarnessId.CLAUDE_CODE.value,
        ),
        select(pricing.c.bucket_epoch).where(pricing.c.source_id == source_id, within(pricing.c.origin_node, origins)),
    )).all()
    if epochs:
        aliases = claude_aliases(conn, source_id, portable_source)
        displace_imports(conn, ((alias, epoch) for alias in aliases for epoch in epochs))


def displace_imports(
    conn: Connection, quarters: Iterable[tuple[str, int]] | Select, *, params: list[dict] | None = None,
) -> None:
    """Remove imported rows in the given (source, epoch) pairs in the caller's write transaction."""
    batches = (quarters,) if isinstance(quarters, Select) else batched(quarters, 400)
    for chunk in batches:
        for table in _LEDGERS:
            conn.execute(delete(table).where(
                imported(table.c.origin_node), tuple_(table.c.source_id, table.c.bucket_epoch).in_(chunk),
            ), params)
