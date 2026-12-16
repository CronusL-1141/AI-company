"""Store this machine's window requests and bind their first session arrivals."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import get_args

from sqlalchemy import case, func, literal, select, type_coerce, update
from sqlalchemy.dialects.sqlite import insert

from aiteam.clock import utc_now
from aiteam.storage.connection import begin_write, get_session
from aiteam.storage.models import SessionLaunchModel
from aiteam.types import LaunchHost, LaunchOutcome, LaunchStatus, SessionLaunch

_TABLE = SessionLaunchModel.__table__
_COLUMNS = _TABLE.c
_PENDING = _COLUMNS.status.in_(("preparing", "opened", "manual", "unknown")) & _COLUMNS.arrived_at.is_(None)
# Distinguish the fixed entry from legacy Terminal scripts and Orca observations.
_TERMINAL_ENTRY = "$.terminal_entry"
_USES_TERMINAL_ENTRY = func.json_extract(_COLUMNS.detail, _TERMINAL_ENTRY) == 1
_ENTRY_OPENED = _USES_TERMINAL_ENTRY & _COLUMNS.opened_at.is_not(None)
_ROSTER_COLUMNS = (
    _COLUMNS.id, _COLUMNS.host, _COLUMNS.cwd, _COLUMNS.project_id, _COLUMNS.source,
    _COLUMNS.source_name, _COLUMNS.source_session_id, _COLUMNS.session_id, _COLUMNS.status,
    _COLUMNS.created_at, _COLUMNS.arrived_at,
)


def _read_launch(row: SessionLaunchModel) -> SessionLaunch:
    launch = row.to_pydantic()
    if launch.status == "arrived":
        launch.reason = ""  # An arrival supersedes an older window reason.
    return launch


class SessionLaunchStore:
    """Persistent state of window commands and hook arrivals in one database."""

    def __init__(self, db_url: str) -> None:
        self._db_url = db_url

    async def create(self, row: SessionLaunch) -> SessionLaunch:
        """Persist the request once, returning the stored row on a retry."""
        statement = insert(_TABLE).values(row.model_dump()).on_conflict_do_nothing(index_elements=[_COLUMNS.id])
        async with get_session(self._db_url) as session:
            await session.execute(statement)
            saved = await session.get(SessionLaunchModel, row.id)
            return saved.to_pydantic()

    async def get(self, launch_id: str) -> SessionLaunch | None:
        async with get_session(self._db_url) as session:
            row = await session.get(SessionLaunchModel, launch_id)
            return _read_launch(row) if row is not None else None

    async def list(self, *, project_id: str = "", status: str = "", limit: int = 50) -> list[SessionLaunch]:
        query = select(SessionLaunchModel).order_by(_COLUMNS.created_at.desc(), _COLUMNS.id.desc()).limit(max(0, limit))
        if project_id:
            query = query.where(_COLUMNS.project_id == project_id)
        if status:
            query = query.where(_COLUMNS.status == status)
        async with get_session(self._db_url) as session:
            return [_read_launch(row) for row in await session.scalars(query)]

    async def counts(self, since: datetime) -> dict[str, int]:
        """Total and per-status counts for requests created at or after ``since``."""
        query = (select(_COLUMNS.status, func.count()).where(_COLUMNS.created_at >= since)
                 .group_by(_COLUMNS.status))
        async with get_session(self._db_url) as session:
            counts = dict.fromkeys(get_args(LaunchStatus), 0)
            counts.update((await session.execute(query)).all())
        return {"total": sum(counts.values()), **counts}

    async def note_terminal_attempt(self, launch_id: str) -> bool:
        """Commit the fixed-entry handoff before the dispatcher can create a terminal."""
        statement = (
            update(_TABLE).where(_COLUMNS.id == launch_id, _COLUMNS.status == "preparing", _COLUMNS.where != "orca")
            .values(actual_where="terminal", detail=func.json_set(_COLUMNS.detail, _TERMINAL_ENTRY, func.json("true")))
            .returning(_COLUMNS.id)
        )
        async with get_session(self._db_url) as session:
            return await session.scalar(statement) is not None

    async def claim_open(self, launch_id: str, *, manual: bool = False) -> SessionLaunch | None:
        """Let exactly one fixed entry consume the stored launch and announce an open terminal."""
        if manual:
            eligible = (_COLUMNS.status == "manual") & _USES_TERMINAL_ENTRY
        else:
            eligible = (
                _COLUMNS.status.in_(("preparing", "unknown"))
                & (_COLUMNS.actual_where == "terminal")
                & _USES_TERMINAL_ENTRY
            )
        statement = (
            update(_TABLE).where(
                _COLUMNS.id == launch_id, eligible, _COLUMNS.opened_at.is_(None), _COLUMNS.arrived_at.is_(None),
            )
            .values(
                status="opened", actual_where="manual" if manual else "terminal", reason="", opened_at=utc_now(),
                detail=func.json_set(_COLUMNS.detail, _TERMINAL_ENTRY, func.json("true")),
            )
            .returning(*_COLUMNS)
        )
        async with get_session(self._db_url) as session:
            row = (await session.execute(statement)).mappings().one_or_none()
            return SessionLaunch.model_validate(row) if row is not None else None

    async def fail_open(self, launch_id: str, reason: str, *, exit_code: int | None = None) -> None:
        """Record a definite CLI failure before a hook arrives."""
        statement = (
            update(_TABLE).where(_COLUMNS.id == launch_id, _ENTRY_OPENED, _COLUMNS.status == "opened")
            .values(status="failed", reason=reason)
        )
        if exit_code is not None:
            statement = statement.values(detail=func.json_set(_COLUMNS.detail, "$.exit_code", exit_code))
        async with get_session(self._db_url) as session:
            await session.execute(statement)

    async def finish(self, launch_id: str, outcome: LaunchOutcome) -> SessionLaunch:
        """Save the window observation and preserve the independent entry and hook results."""
        values = outcome.model_dump()
        values["status"] = case(
            (_ENTRY_OPENED | (_COLUMNS.status == "arrived"), _COLUMNS.status),
            else_=outcome.status,
        )
        values["reason"] = case(
            (_COLUMNS.status == "arrived", ""),
            (_ENTRY_OPENED, _COLUMNS.reason),
            else_=outcome.reason,
        )
        keep_entry = _USES_TERMINAL_ENTRY if outcome.status == "unknown" else _ENTRY_OPENED
        values["actual_where"] = case((keep_entry, _COLUMNS.actual_where), else_=outcome.actual_where)
        detail = literal(outcome.detail, type_=_COLUMNS.detail.type)
        values["detail"] = case((keep_entry, func.json_patch(detail, _COLUMNS.detail)), else_=detail)
        if outcome.status == "opened":
            values["opened_at"] = func.coalesce(_COLUMNS.opened_at, type_coerce(utc_now(), _COLUMNS.opened_at.type))
        statement = update(_TABLE).where(_COLUMNS.id == launch_id).values(values).returning(*_COLUMNS)
        async with get_session(self._db_url) as session:
            row = (await session.execute(statement)).mappings().one_or_none()
            if row is None:
                raise KeyError(launch_id)
            return SessionLaunch.model_validate(row)

    async def recover_interrupted(self) -> None:
        """A restarted API cannot know if its predecessor reached the window command."""
        async with get_session(self._db_url) as session:
            await session.execute(update(_TABLE).where(_COLUMNS.status == "preparing")
                                  .values(status="unknown", reason="interrupted"))

    async def has_pending(self) -> bool:
        query = select(select(_COLUMNS.id).where(_PENDING).exists())
        async with get_session(self._db_url) as session:
            return bool(await session.scalar(query))

    async def bind(
        self, *, host: LaunchHost, session_id: str, cwd: str, launch_id: str = "", at: datetime,
        wait_s: float | None = None,
    ) -> SessionLaunch | None:
        """Claim a pending launch by Claude Code id or a Codex marker and resolved directory."""
        if not session_id:
            return None
        statement = update(_TABLE).where(_PENDING, _COLUMNS.host == host)
        if host == "claude_code":
            statement = statement.where(_COLUMNS.session_id == session_id)
        else:
            if not launch_id or not cwd:
                return None
            claims = _TABLE.alias()
            taken = select(claims.c.id).where(claims.c.session_id == session_id).exists()
            statement = statement.where(
                _COLUMNS.id == launch_id, _COLUMNS.cwd == cwd, _COLUMNS.session_id.is_(None), ~taken,
            )
        statement = statement.values(
            session_id=session_id, status="arrived", reason="", arrived_at=at,
        ).returning(*_COLUMNS)
        async with get_session(self._db_url) as session:
            # The conditional UPDATE is itself atomic. Only a caller with a
            # shorter foreground deadline needs to override SQLite's lock wait.
            if wait_s is not None:
                await begin_write(session, wait_s=wait_s)
            row = (await session.execute(statement)).mappings().one_or_none()
            return SessionLaunch.model_validate(row) if row is not None else None

    async def for_sessions(self, session_ids: Iterable[str]) -> dict[str, SessionLaunch]:
        """Arrival provenance for the roster, with the prompt and other request details omitted."""
        ids = sorted(set(session_ids))
        if not ids:
            return {}
        query = select(*_ROSTER_COLUMNS).where(_COLUMNS.session_id.in_(ids), _COLUMNS.status == "arrived")
        async with get_session(self._db_url) as session:
            return {row.session_id: SessionLaunch.model_validate({**row, "prompt": ""})
                    for row in (await session.execute(query)).mappings()}

    async def codex_launches(self, project_id: str, markers: Iterable[str]) -> set[str]:
        """Verify the UI's launch provenance even when its first thread is no longer displayed."""
        ids = set(markers)
        if not ids:
            return set()
        query = select(_COLUMNS.id).where(
            _COLUMNS.id.in_(ids), _COLUMNS.host == "codex", _COLUMNS.project_id == project_id,
            _COLUMNS.status.in_(("opened", "manual", "arrived")),
        )
        async with get_session(self._db_url) as session:
            return set(await session.scalars(query))
