"""Channel identities of this machine's main sessions: rows of three local tables.

* ``channel_session_identities``: one row per session (host, project, working folder, task);
* ``channel_session_names``: one row per name in use, base and declared alike. Its
  primary key (project, name) is what keeps a name to one holder;
* ``channel_identity_declarations``: one row per observed channel_identity call.

The rules (which name a session gets, who may take a declared name, who is present)
live in ``aiteam.api.channel_identity``; this module reads rows and runs the writes
those rules decide. Every guard of a write is a condition in its SQL, so the
outcome holds whatever runs at the same time, in this process or another.

Nothing here touches read watermarks (machine check I26, item 7).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError

from aiteam.clock import utc_now
from aiteam.storage.connection import begin_write, get_session
from aiteam.storage.lane_queries import LEADER_ROLE
from aiteam.storage.models import (
    AgentModel,
    ChannelIdentityDeclarationModel,
    ChannelSessionIdentityModel,
    ChannelSessionNameModel,
)
from aiteam.types import (
    ChannelDeclaration,
    ChannelDeclarationState,
    ChannelSessionIdentity,
    HarnessId,
)

_ROW = ChannelSessionIdentityModel
_NAME = ChannelSessionNameModel
_CALL = ChannelIdentityDeclarationModel
BASE, DECLARED = "base", "declared"
# Outcomes a session's model is told about.
TOLD_STATES = (ChannelDeclarationState.APPLIED, ChannelDeclarationState.REJECTED, ChannelDeclarationState.RELEASED)


@dataclass(frozen=True)
class NameChange:
    """What an applied declaration does to the session's declared name.

    ``keep``: it already holds ``name``; ``take``: ``name`` is free; ``transfer``: it
    takes ``name`` from ``from_session``, which is gone; ``clear``: it drops its own.
    """

    kind: Literal["keep", "take", "transfer", "clear"]
    name: str = ""
    from_session: str = ""


@dataclass(frozen=True)
class TaskChange:
    """What an applied declaration does to the session's task: ``task_id`` None clears it."""

    task_id: str | None


@dataclass(frozen=True)
class Settlement:
    """The writes one settled call makes, decided by the rules outside any transaction.

    ``name`` / ``task`` are None when the call does not set that part (left out, or
    a newer declaration had set it). ``released`` is the former holder's row when a
    name passes on.
    """

    call: ChannelDeclaration
    at: datetime
    name: NameChange | None = None
    task: TaskChange | None = None
    released: ChannelDeclaration | None = None


SettleResult = Literal["settled", "already", "stale", "taken"]


@dataclass(frozen=True)
class Note:
    """What a session's model is told at one prompt, read in the transaction that claims it."""

    identity: ChannelSessionIdentity
    outcomes: list[ChannelDeclaration]
    names_due: bool


class _SettleAbortedError(Exception):
    """Roll the settling transaction back; ``result`` says why."""

    def __init__(self, result: SettleResult) -> None:
        super().__init__(result)
        self.result = result


class ChannelIdentityStore:
    """Rows of the channel identity tables in one database."""

    def __init__(self, db_url: str) -> None:
        self._db_url = db_url

    # ------------------------------------------------------------ identities

    async def get(self, session_id: str) -> ChannelSessionIdentity | None:
        found = await self.get_many([session_id])
        return found[0] if found else None

    async def get_many(self, session_ids: Iterable[str], *, project_id: str | None = None,
                       ) -> list[ChannelSessionIdentity]:
        """These sessions' rows (those of ``project_id`` only, when given), newest first."""
        ids = sorted(set(session_ids))
        if not ids:
            return []
        query = select(_ROW).where(_ROW.session_id.in_(ids))
        if project_id is not None:
            query = query.where(_ROW.project_id == project_id)
        return await self._assembled(query)

    async def in_project(
        self, project_id: str, *, created_since: datetime | None = None, limit: int | None = None,
    ) -> list[ChannelSessionIdentity]:
        """Rows of the project, newest first: those created since a time, or the newest ``limit``."""
        query = select(_ROW).where(_ROW.project_id == project_id)
        if created_since is not None:
            query = query.where(_ROW.created_at >= created_since)
        if limit is not None:
            query = query.limit(limit)
        return await self._assembled(query)

    async def count_in_project(self, project_id: str) -> int:
        """Count every identity, independently of any roster limit."""
        query = select(func.count()).select_from(_ROW).where(_ROW.project_id == project_id)
        async with get_session(self._db_url) as session:
            return (await session.execute(query)).scalar_one()

    async def by_name(self, project_id: str, name: str) -> ChannelSessionIdentity | None:
        """The session holding ``name`` (base or declared) in the project."""
        holder = await self.name_holder(project_id, name)
        return await self.get(holder[0]) if holder is not None else None

    async def name_holder(self, project_id: str, name: str) -> tuple[str, str] | None:
        """(session id, "base" or "declared") of the holder of ``name`` in the project, or None."""
        query = select(_NAME.session_id, _NAME.kind).where(_NAME.project_id == project_id, _NAME.name == name)
        async with get_session(self._db_url) as session:
            row = (await session.execute(query)).first()
        return (row[0], row[1]) if row is not None else None

    async def by_task_prefix(self, project_id: str, prefix: str) -> list[ChannelSessionIdentity]:
        """Sessions whose declared task id starts with ``prefix`` (lowercase hex)."""
        if not prefix:
            return []
        upper = prefix[:-1] + chr(ord(prefix[-1]) + 1)
        return await self._assembled(select(_ROW).where(
            _ROW.project_id == project_id, _ROW.task_id >= prefix, _ROW.task_id < upper,
        ))

    async def cc_sessions(self, project_id: str) -> list[str]:
        """The session ids of every Claude Code row of the project."""
        query = select(_ROW.session_id).where(
            _ROW.project_id == project_id, _ROW.harness == HarnessId.CLAUDE_CODE.value,
        )
        async with get_session(self._db_url) as session:
            return list((await session.execute(query)).scalars())

    async def _assembled(self, query) -> list[ChannelSessionIdentity]:
        """Rows of ``query`` with their names, newest first."""
        async with get_session(self._db_url) as session:
            return await _assemble(session, query)

    async def create(self, identity: ChannelSessionIdentity) -> Literal["created", "exists", "taken"]:
        """Give a session its row and base name in one transaction.

        "exists": the session has a row already (nothing written); "taken": the base
        name is somebody's name in the project (nothing written, try the next one).
        """
        now = utc_now()
        try:
            async with get_session(self._db_url) as session:
                await begin_write(session)
                inserted = await session.execute(sqlite_insert(_ROW).values(
                    session_id=identity.session_id, harness=identity.harness.value,
                    project_id=identity.project_id, cwd=identity.cwd, created_at=now, updated_at=now,
                ).on_conflict_do_nothing(index_elements=["session_id"]))
                if inserted.rowcount == 0:
                    return "exists"
                session.add(_NAME(project_id=identity.project_id, name=identity.base_name,
                                  session_id=identity.session_id, kind=BASE, since=now))
                await session.flush()
        except IntegrityError:
            return "taken"
        return "created"

    # ------------------------------------------------------------ declarations

    async def stash(self, call: ChannelDeclaration) -> None:
        """Keep a call's arguments from its start; a call already recorded is left as it is."""
        async with get_session(self._db_url) as session:
            await session.execute(sqlite_insert(_CALL).values(**_call_values(call)).on_conflict_do_nothing(
                index_elements=["session_id", "call_id"],
            ))

    async def declaration(self, session_id: str, call_id: str) -> ChannelDeclaration | None:
        query = select(_CALL).where(_CALL.session_id == session_id, _CALL.call_id == call_id)
        async with get_session(self._db_url) as session:
            row = (await session.execute(query)).scalars().first()
            return row.to_pydantic() if row is not None else None

    async def settle(self, plan: Settlement) -> SettleResult:
        """Record one call's outcome and make its writes, all or nothing.

        Guards, each a condition of its statement: a call is settled once (G3); a
        field is set only by a call newer than the one that set it last (G2); a name
        has one holder (G1, the name table's key); a name passes on, or is kept, only
        with the holder it was judged to have (G4). "stale" / "taken": the state moved
        after the rules looked, decide again.
        """
        try:
            async with get_session(self._db_url) as session:
                await begin_write(session)
                await self._record_outcome(session, plan.call)
                await self._apply(session, plan)
        except _SettleAbortedError as abort:
            return abort.result
        except IntegrityError:
            return "taken"  # the name went to someone between the look-up and the write (G1)
        return "settled"

    async def _record_outcome(self, session, call: ChannelDeclaration) -> None:
        values = _call_values(call)
        if call.call_id is not None:
            settled = await session.execute(update(_CALL).where(
                _CALL.session_id == call.session_id, _CALL.call_id == call.call_id,
                _CALL.state == ChannelDeclarationState.PENDING.value,
            ).values(**{key: value for key, value in values.items() if key not in ("id", "created_at", "started_at")}))
            if settled.rowcount:
                return
            known = await session.execute(select(_CALL.id).where(
                _CALL.session_id == call.session_id, _CALL.call_id == call.call_id,
            ))
            if known.first() is not None:
                raise _SettleAbortedError("already")
        session.add(_CALL(**values))

    async def _apply(self, session, plan: Settlement) -> None:
        if plan.call.state != ChannelDeclarationState.APPLIED:
            return
        session_id, at, now = plan.call.session_id, plan.at, utc_now()
        if plan.name is not None:
            await _set_field(session, session_id, _ROW.name_applied_at, at, {"name_applied_at": at, "updated_at": now})
        if plan.task is not None:
            await _set_field(session, session_id, _ROW.task_applied_at, at, {
                "task_id": plan.task.task_id, "task_applied_at": at, "updated_at": now,
            })
        if plan.name is None:
            return
        project_id, name = plan.call.project_id, plan.name.name
        if plan.name.kind == "keep":
            # G4 for a kept name: the session still holds it (re-asserted, as a transfer moves it).
            kept = await session.execute(update(_NAME).where(
                _NAME.project_id == project_id, _NAME.name == name, _NAME.kind == DECLARED,
                _NAME.session_id == session_id,
            ).values(session_id=session_id))
            if kept.rowcount != 1:
                raise _SettleAbortedError("taken")
            return
        await session.execute(delete(_NAME).where(
            _NAME.session_id == session_id, _NAME.kind == DECLARED, _NAME.name != name,
        ))
        if plan.name.kind == "take":
            session.add(_NAME(project_id=project_id, name=name, session_id=session_id, kind=DECLARED, since=at))
            await session.flush()
        elif plan.name.kind == "transfer":
            moved = await session.execute(update(_NAME).where(
                _NAME.project_id == project_id, _NAME.name == name, _NAME.kind == DECLARED,
                _NAME.session_id == plan.name.from_session,
            ).values(session_id=session_id, since=at))
            if moved.rowcount != 1:
                raise _SettleAbortedError("taken")
            if plan.released is not None:
                session.add(_CALL(**_call_values(plan.released)))

    async def note_due(self, session_id: str, context_gen: str, *, names_wanted: bool) -> bool:
        """Whether the session has outcomes not told yet, or names due in this context. No lock taken."""
        untold = select(_CALL.id).where(_untold(session_id)).limit(1)
        names = select(_ROW.session_id).where(_ROW.session_id == session_id, _names_due(context_gen)).limit(1)
        async with get_session(self._db_url) as session:
            if (await session.execute(untold)).first() is not None:
                return True
            return names_wanted and (await session.execute(names)).first() is not None

    async def claim_note(self, session_id: str, context_gen: str, *, names_wanted: bool, now: datetime,
                         wait_s: float) -> Note | None:
        """What the session is told now, all from one snapshot, and marked told; None without a row.

        The outcomes not told yet, oldest first; whether the names are due in this
        context; the session's identity as it is once those are claimed. Waits at
        most ``wait_s`` for the write lock (OperationalError past it).
        """
        async with get_session(self._db_url) as session:
            await begin_write(session, wait_s=wait_s)
            rows = list((await session.execute(select(_CALL).where(_untold(session_id)).order_by(
                _CALL.settled_at, _CALL.created_at))).scalars())
            if rows:
                await session.execute(update(_CALL).where(_CALL.id.in_([row.id for row in rows])).values(told_at=now))
            names_due = names_wanted and bool((await session.execute(update(_ROW).where(
                _ROW.session_id == session_id, _names_due(context_gen),
            ).values(names_told_context=context_gen))).rowcount)
            found = await _assemble(session, select(_ROW).where(_ROW.session_id == session_id))
            if not found:
                return None
            return Note(identity=found[0], outcomes=[row.to_pydantic() for row in rows], names_due=names_due)

    async def declarations(self, session_id: str) -> list[ChannelDeclaration]:
        """Every recorded call of a session, oldest first (diagnostics and tests)."""
        query = select(_CALL).where(_CALL.session_id == session_id).order_by(_CALL.created_at)
        async with get_session(self._db_url) as session:
            return [row.to_pydantic() for row in (await session.execute(query)).scalars()]

    # ------------------------------------------------------------ activity

    async def codex_hosts(self, project_id: str, session_id: str | None = None) -> list[tuple[str, int, float]]:
        """Observed root processes that may outlive a detectable writer lock."""
        query = select(AgentModel.session_id, AgentModel.codex_host_pid, AgentModel.codex_host_started_at).where(
            AgentModel.project_id == project_id, AgentModel.harness == HarnessId.CODEX.value,
            AgentModel.role == LEADER_ROLE, AgentModel.session_id.is_not(None),
            AgentModel.codex_host_pid.is_not(None), AgentModel.codex_host_started_at.is_not(None),
        )
        if session_id is not None:
            query = query.where(AgentModel.session_id == session_id)
        async with get_session(self._db_url) as session:
            return [tuple(row) for row in (await session.execute(query)).all()]

    async def codex_home_dir(self, session_id: str) -> Path | None:
        """Read the latest Codex Leader's home, rejecting conflicting homes at the same time."""
        query = select(AgentModel.codex_home_dir, AgentModel.last_active_at).where(
            AgentModel.role == LEADER_ROLE, AgentModel.session_id == session_id,
            AgentModel.harness == HarnessId.CODEX.value,
        ).order_by(AgentModel.last_active_at.desc().nulls_last())
        async with get_session(self._db_url) as session:
            rows = (await session.execute(query)).all()
        if not rows:
            return None
        latest = rows[0].last_active_at
        homes = {home for home, active_at in rows if active_at == latest and home}
        return Path(homes.pop()) if len(homes) == 1 else None

    async def leader_activity(
        self, *, session_ids: Iterable[str] | None = None, project_id: str | None = None,
        harness: HarnessId | None = None, since: datetime | None = None,
    ) -> dict[str, datetime]:
        """Latest activity of the Leader rows of these sessions (or of a project's, since a time).

        Codex uses this only for display order. Window evidence determines presence.
        """
        query = select(AgentModel.session_id, AgentModel.last_active_at).where(
            AgentModel.role == LEADER_ROLE, AgentModel.session_id.is_not(None),
            AgentModel.last_active_at.is_not(None),
        )
        if session_ids is not None:
            query = query.where(AgentModel.session_id.in_(sorted(set(session_ids))))
        if project_id is not None:
            query = query.where(AgentModel.project_id == project_id)
        if harness is not None:
            query = query.where(AgentModel.harness == harness.value)
        if since is not None:
            query = query.where(AgentModel.last_active_at >= since)
        async with get_session(self._db_url) as session:
            rows = (await session.execute(query)).all()
        latest: dict[str, datetime] = {}
        for session_id, active in rows:
            if session_id not in latest or active > latest[session_id]:
                latest[session_id] = active
        return latest


async def _assemble(session, query) -> list[ChannelSessionIdentity]:
    """Rows of ``query`` with their names (from the name table), newest first."""
    rows = list((await session.execute(query.order_by(_ROW.created_at.desc(), _ROW.session_id))).scalars())
    if not rows:
        return []
    names = (await session.execute(select(_NAME.session_id, _NAME.kind, _NAME.name).where(
        _NAME.session_id.in_([row.session_id for row in rows]),
    ))).all()
    by_session: dict[str, dict[str, str]] = {}
    for session_id, kind, name in names:
        by_session.setdefault(session_id, {})[kind] = name
    return [row.to_pydantic(base_name=by_session.get(row.session_id, {}).get(BASE, ""),
                            declared_name=by_session.get(row.session_id, {}).get(DECLARED))
            for row in rows]


def _untold(session_id: str):
    """The session's outcomes its model has not been told."""
    return and_(_CALL.session_id == session_id, _CALL.told_at.is_(None),
                _CALL.state.in_([state.value for state in TOLD_STATES]))


def _names_due(context_gen: str):
    """The names were not told in this context generation."""
    return or_(_ROW.names_told_context.is_(None), _ROW.names_told_context != context_gen)


async def _set_field(session, session_id: str, applied_at, at: datetime, values: dict) -> None:
    """Set one declared field, only for a call newer than the one that set it last (G2)."""
    changed = await session.execute(update(_ROW).where(
        _ROW.session_id == session_id, or_(applied_at.is_(None), applied_at < at),
    ).values(**values))
    if changed.rowcount != 1:
        raise _SettleAbortedError("stale")


def _call_values(call: ChannelDeclaration) -> dict:
    return {
        "id": call.id, "session_id": call.session_id, "project_id": call.project_id, "call_id": call.call_id,
        "want_name": call.want_name, "want_task": call.want_task, "want_project": call.want_project,
        "state": call.state.value,
        "reason": call.reason.value if call.reason else "", "problem": call.problem, "holder": call.holder[:64],
        "from_session_id": call.from_session_id, "superseded": call.superseded,
        "started_at": call.started_at, "settled_at": call.settled_at, "told_at": call.told_at,
        "created_at": call.created_at,
    }
