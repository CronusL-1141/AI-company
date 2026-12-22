"""The Claude Code config folder each of this machine's sessions reported: one local table.

``aiteam.api.cc_config_scope`` decides when to read and when to store; this module
runs the SQL. A stored folder is only ever read from.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from aiteam.storage.connection import begin_write, get_session
from aiteam.storage.models import CcSessionConfigDirModel

_ROW = CcSessionConfigDirModel


class CcSessionConfigDirStore:
    """Rows of ``cc_session_config_dirs`` in one database."""

    def __init__(self, db_url: str) -> None:
        self._db_url = db_url

    async def get_many(self, session_ids: Iterable[str]) -> dict[str, str]:
        """The stored folder of each of these sessions that has one."""
        ids = sorted(set(session_ids))
        if not ids:
            return {}
        query = select(_ROW.session_id, _ROW.config_dir).where(_ROW.session_id.in_(ids))
        async with get_session(self._db_url) as session:
            return dict((await session.execute(query)).all())

    async def folders(self) -> list[str]:
        """Every folder a session is stored with."""
        async with get_session(self._db_url) as session:
            return list(await session.scalars(select(_ROW.config_dir).distinct()))

    async def save(self, session_id: str, config_dir: str, *, seen_at: datetime, forget_before: datetime) -> None:
        """Store the session's folder as seen at ``seen_at``; rows not seen since ``forget_before`` go."""
        async with get_session(self._db_url) as session:
            await begin_write(session)
            await session.execute(sqlite_insert(_ROW).values(
                session_id=session_id, config_dir=config_dir, last_seen_at=seen_at,
            ).on_conflict_do_update(index_elements=["session_id"],
                                    set_={"config_dir": config_dir, "last_seen_at": seen_at}))
            await session.execute(delete(_ROW).where(_ROW.last_seen_at < forget_before))
