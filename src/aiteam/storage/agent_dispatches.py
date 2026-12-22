"""Dispatch records: one row per dispatch, wake or handback, never rewritten or deleted.

Writes are idempotent by id (aiteam.services.dispatch_capture.dispatch_id): a
redelivered hook event or a second backfill run inserts nothing. One gap may be filled
later, the caller: a sub-agent whose start was lost is not known yet while its first
calls arrive (aiteam.api.tool_call_reconcile).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from aiteam.storage.connection import get_session
from aiteam.storage.models import AgentDispatchModel
from aiteam.types import AgentDispatch

_TABLE = AgentDispatchModel.__table__
# A list of lanes needs titles and times; the prompt and report heads stay behind.
_LIST_COLUMNS = tuple(column for column in _TABLE.c if column.name != "body_head")


def dispatch_row(record: AgentDispatch) -> dict[str, Any]:
    """The column values of a record, as written."""
    return {
        "id": record.id,
        "session_id": record.session_id,
        "kind": record.kind.value,
        "call_id": record.call_id,
        "caller_agent_id": record.caller_agent_id,
        "subject_host_id": record.subject_host_id,
        "harness": record.harness.value if record.harness else None,
        "title": record.title,
        "agent_type": record.agent_type,
        "model": record.model,
        "body_head": record.body_head,
        "occurred_at": record.occurred_at,
        "source": record.source.value,
    }


def _record(row: Mapping[str, Any]) -> AgentDispatch:
    values = {key: value for key, value in row.items() if value is not None}
    return AgentDispatch.model_validate(values)


class AgentDispatchRepository:
    def __init__(self, db_url: str) -> None:
        self._db_url = db_url

    async def record(self, record: AgentDispatch) -> None:
        """Insert the record; of one that is there already only a missing caller is filled in."""
        statement = insert(_TABLE).values(dispatch_row(record))
        caller = statement.excluded.caller_agent_id
        async with get_session(self._db_url) as session:
            await session.execute(statement.on_conflict_do_update(
                index_elements=["id"], set_={"caller_agent_id": caller},
                where=_TABLE.c.caller_agent_id.is_(None) & caller.is_not(None)))

    async def for_sessions(self, session_ids: Iterable[str], *, with_bodies: bool = False) -> list[AgentDispatch]:
        """Every record of these sessions, oldest first (served by the session/time index).

        Without ``with_bodies`` the prompt and report heads come back empty.
        """
        ids = sorted(set(session_ids))
        if not ids:
            return []
        columns = tuple(_TABLE.c) if with_bodies else _LIST_COLUMNS
        query = (select(*columns).where(_TABLE.c.session_id.in_(ids))
                 .order_by(_TABLE.c.occurred_at, _TABLE.c.id))
        async with get_session(self._db_url) as session:
            return [_record(row) for row in (await session.execute(query)).mappings()]

    async def bodies(self, record_ids: Iterable[str]) -> dict[str, str]:
        """The prompt or report head of each of these records, by id."""
        ids = sorted(set(record_ids))
        if not ids:
            return {}
        query = select(_TABLE.c.id, _TABLE.c.body_head).where(_TABLE.c.id.in_(ids))
        async with get_session(self._db_url) as session:
            return {row.id: row.body_head or "" for row in await session.execute(query)}
