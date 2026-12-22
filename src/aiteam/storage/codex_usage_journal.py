"""Atomic, explicitly selected SQLite storage for native Codex usage facts."""

from __future__ import annotations

from typing import Any, NamedTuple

from sqlalchemy import func, insert, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession

from aiteam.storage import codex_usage_charges
from aiteam.storage.connection import get_session
from aiteam.storage.engine_pool import engine_pool
from aiteam.storage.models import (
    Base,
    CodexUsageChargeModel,
    CodexUsageObservationModel,
    CodexUsageSourceCursorModel,
    PricingCatalogPeriodModel,
    PricingUsageBucketModel,
)
from aiteam.types import CodexUsageObservation, CodexUsageScanBatch, CodexUsageSourceCursor

_LOOKUP_CHUNK = 400
# Context fields stored in a column of their own. A cursor payload is validated with
# unknown fields forbidden, so a field added to it would stop an earlier release from
# reading the file again after a downgrade.
_CONTEXT_BESIDE_PAYLOAD = {"context": {"ledger_seen"}}


class SourceReadState(NamedTuple):
    """A log file as its last scan found it, and how far that scan got."""

    size: int
    mtime_ns: int
    offset: int
    finished: bool  # read to the end of what the file held then


def _cursor(row: CodexUsageSourceCursorModel) -> CodexUsageSourceCursor:
    """A saved cursor, with the context fields kept beside its payload put back."""
    cursor = CodexUsageSourceCursor.model_validate(row.payload)
    if row.ledger_seen is None:
        return cursor
    return cursor.model_copy(update={"context": cursor.context.model_copy(update={"ledger_seen": row.ledger_seen})})


def observation_row(item: CodexUsageObservation, seq: int) -> dict[str, Any]:
    """A fact as its table's column values: the payload, and the fields copied beside it for lookups."""
    return {
        "observation_id": item.observation_id, "source_namespace": item.source_namespace,
        "source_id": item.source_id, "saved_at": item.saved_at, "payload": item.model_dump(mode="json"),
        "seq": seq, "kind": item.kind, "occurred_at": item.occurred_at,
        "response_id": item.response_id, "session_id": item.session_id,
    }


async def _insert_new_facts(session: AsyncSession, observations: list[CodexUsageObservation]) -> None:
    """Append the facts not recorded yet, numbered after the latest one."""
    known: set[str] = set()
    ids = [observation.observation_id for observation in observations]
    for offset in range(0, len(ids), _LOOKUP_CHUNK):
        known.update((await session.scalars(select(CodexUsageObservationModel.observation_id).where(
            CodexUsageObservationModel.observation_id.in_(ids[offset:offset + _LOOKUP_CHUNK]),
        ))).all())
    fresh = list({item.observation_id: item for item in observations if item.observation_id not in known}.values())
    if not fresh:
        return
    last = int(await session.scalar(select(func.coalesce(func.max(CodexUsageObservationModel.seq), 0))))
    await session.execute(insert(CodexUsageObservationModel), [
        observation_row(item, seq) for seq, item in enumerate(fresh, last + 1)
    ])


class CodexUsageJournalRepository:
    """Never requires account rows or initializes unrelated application tables."""

    def __init__(self, db_url: str) -> None:
        if not isinstance(db_url, str) or not db_url.strip():
            raise ValueError("an explicit usage journal database URL is required")
        if make_url(db_url).get_backend_name() != "sqlite":
            raise ValueError("usage journaling requires an explicit SQLite database")
        self._db_url = db_url

    @property
    def db_url(self) -> str:
        """The explicitly selected database, for what is derived from its facts."""
        return self._db_url

    async def init_db(self) -> None:
        async with engine_pool.get_engine(self._db_url).begin() as connection:
            await connection.execute(text("BEGIN IMMEDIATE"))
            await connection.run_sync(Base.metadata.create_all, tables=[
                CodexUsageObservationModel.__table__, CodexUsageSourceCursorModel.__table__,
                CodexUsageChargeModel.__table__, PricingCatalogPeriodModel.__table__,
                PricingUsageBucketModel.__table__,
            ])

    async def get_cursor(self, source_id: str) -> CodexUsageSourceCursor | None:
        async with get_session(self._db_url) as session:
            row = await session.get(CodexUsageSourceCursorModel, source_id)
            return None if row is None else _cursor(row)

    async def list_cursors(self, *, limit: int = 1000) -> list[CodexUsageSourceCursor]:
        async with get_session(self._db_url) as session:
            rows = await session.scalars(select(CodexUsageSourceCursorModel).order_by(
                CodexUsageSourceCursorModel.source_id,
            ).limit(max(1, min(limit, 10000))))
            return [_cursor(row) for row in rows]

    async def list_observations(self, *, limit: int = 1000) -> list[CodexUsageObservation]:
        async with get_session(self._db_url) as session:
            rows = await session.scalars(select(CodexUsageObservationModel).order_by(
                CodexUsageObservationModel.saved_at, CodexUsageObservationModel.observation_id,
            ).limit(max(1, min(limit, 10000))))
            # A payload that cannot be read back is None (storage.compressed_columns).
            return [CodexUsageObservation.model_validate(row.payload) for row in rows if row.payload is not None]

    async def count_observations(self) -> int:
        async with get_session(self._db_url) as session:
            return int(await session.scalar(select(func.count()).select_from(CodexUsageObservationModel)))

    async def commit_batch(self, batch: CodexUsageScanBatch) -> bool:
        """Reject stale scans before inserting anything; facts and cursor commit together.

        New facts are numbered in recording order inside the write reservation,
        so the numbering has no gaps or races between writers. What an earlier scan
        already recorded (the same bytes, the same response) is left as it is.
        """
        batch = CodexUsageScanBatch.model_validate(batch.model_dump(mode="python"))
        cursor = batch.cursor
        if cursor.revision != (batch.expected_revision or 0) + 1:
            raise ValueError("cursor revision must advance exactly once")
        for observation in batch.observations:
            if (
                observation.source_namespace != cursor.source_namespace
                or observation.source_id != cursor.source_id
                or observation.generation != cursor.generation
                or observation.byte_end > cursor.offset
            ):
                raise ValueError("journal facts must belong to their committed source range")
        async with get_session(self._db_url) as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            row = await session.get(CodexUsageSourceCursorModel, cursor.source_id)
            actual_revision = None if row is None else row.revision
            if actual_revision != batch.expected_revision:
                return False
            if row is not None:
                previous = _cursor(row)
                if cursor.source_namespace != previous.source_namespace or (
                    cursor.generation < previous.generation
                    or (cursor.generation == previous.generation and cursor.offset < previous.offset)
                ):
                    raise ValueError("a cursor cannot rewind within its generation")
            await _insert_new_facts(session, batch.observations)
            await codex_usage_charges.enter(session, batch)
            if row is None:
                row = CodexUsageSourceCursorModel(source_id=cursor.source_id)
                session.add(row)
            row.source_namespace = cursor.source_namespace
            row.revision = cursor.revision
            row.payload = cursor.model_dump(mode="json", exclude=_CONTEXT_BESIDE_PAYLOAD)
            row.ledger_seen = cursor.context.ledger_seen
            await session.flush()
            return True

    async def read_states(self, namespace: str) -> dict[str, SourceReadState]:
        """How far each source of a storage has been read, for telling which files changed since.

        Sources read before their file's size and time were kept are left out: they
        are read again, and what they already recorded is recognised.
        """
        statement = text(
            "SELECT source_id, json_extract(payload, '$.source_size'), json_extract(payload, '$.source_mtime_ns'), "
            "json_extract(payload, '$.offset'), json_extract(payload, '$.status') FROM codex_usage_source_cursors "
            "WHERE source_namespace = :namespace AND json_extract(payload, '$.source_mtime_ns') IS NOT NULL")
        async with get_session(self._db_url) as session:
            rows = (await session.execute(statement, {"namespace": namespace})).all()
        return {source: SourceReadState(size, mtime_ns, offset, status != "scan_limited")
                for source, size, mtime_ns, offset, status in rows}
