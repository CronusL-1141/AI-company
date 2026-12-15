"""Channel identities of this machine's main sessions: rows of four local tables.

* ``channel_session_identities``: one row per session (host, project, working folder);
* ``channel_session_names``: one row per base, declared or old name. Its
  primary key (project, name) is what keeps a name to one holder;
* ``channel_session_tasks``: one row per session and task, with a timestamp even after a drop;
* ``channel_identity_declarations``: one row per observed channel_identity call.

The rules (which name a session gets, who may take a declared name, who is present)
live in ``aiteam.api.channel_identity``; this module reads rows and runs the writes
those rules decide. Every guard of a write is a condition in its SQL, so the
outcome holds whatever runs at the same time, in this process or another.

Nothing here touches read watermarks (machine check I26, item 7).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Literal

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from aiteam.clock import utc_now
from aiteam.storage.connection import begin_write, get_session, unit_of_work
from aiteam.storage.lane_queries import LEADER_ROLE
from aiteam.storage.models import (
    AgentModel,
    ChannelIdentityDeclarationModel,
    ChannelSessionIdentityModel,
    ChannelSessionNameModel,
    ChannelSessionTaskModel,
)
from aiteam.types import (
    MAX_CHANNEL_TASKS,
    ChannelClaimRejection,
    ChannelDeclaration,
    ChannelDeclarationDetails,
    ChannelDeclarationState,
    ChannelSessionIdentity,
    HarnessId,
)

_ROW = ChannelSessionIdentityModel
_NAME = ChannelSessionNameModel
_CALL = ChannelIdentityDeclarationModel
_TASK = ChannelSessionTaskModel
BASE, DECLARED, OLD = "base", "declared", "old"
# Outcomes a session's model is told about.
TOLD_STATES = (ChannelDeclarationState.APPLIED, ChannelDeclarationState.REJECTED, ChannelDeclarationState.RELEASED)


@dataclass(frozen=True)
class NameHolder:
    """The name row the API considered when it allowed a claim."""

    session_id: str
    kind: str
    since: datetime


@dataclass(frozen=True)
class NameChange:
    """The new declared name (empty clears it) and its expected previous holder."""

    name: str = ""
    holder: NameHolder | None = None


@dataclass(frozen=True)
class TaskChange:
    """Resolved task IDs to add or drop, with an optional clear before the add."""

    add: tuple[str, ...] = ()
    drop: tuple[str, ...] = ()
    clear: bool = False


@dataclass(frozen=True)
class _TaskProjection:
    change: TaskChange
    added: tuple[str, ...] = ()
    dropped: tuple[str, ...] = ()
    count: int = 0


@dataclass(frozen=True)
class Settlement:
    """The writes one settled call makes, decided by the rules outside any transaction.

    ``name`` / ``task`` are None when the call does not set that part.
    ``released`` is the former holder's notice when its current name passes on.
    """

    call: ChannelDeclaration
    at: datetime
    name: NameChange | None = None
    task: TaskChange | None = None
    released: ChannelDeclaration | None = None
    count_takeover_unread: Callable[[], Awaitable[int | None]] | None = None


SettleRetry = Literal["already", "stale", "taken"]


@dataclass(frozen=True)
class Note:
    """What a session's model is told at one prompt, read in the transaction that claims it."""

    identity: ChannelSessionIdentity
    outcomes: list[ChannelDeclaration]
    names_due: bool


class _SettleAbortedError(Exception):
    """Roll the settling transaction back; ``result`` says why."""

    def __init__(self, result: SettleRetry) -> None:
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

    async def by_names(self, project_id: str, names: Iterable[str]) -> dict[str, ChannelSessionIdentity]:
        """Resolve a batch of spellings against this project's currently held names."""
        requested = set(names)
        if not requested:
            return {}
        holders = select(_NAME.session_id).where(_NAME.project_id == project_id, _NAME.name.in_(requested))
        found = await self._assembled(select(_ROW).where(
            _ROW.project_id == project_id, _ROW.session_id.in_(holders),
        ))
        return {
            name: row for row in found for name in (row.base_name, row.name, *row.old_names)
            if name in requested
        }

    async def by_name(self, project_id: str, name: str) -> ChannelSessionIdentity | None:
        """The session holding this name in the project, including old names."""
        async with get_session(self._db_url) as session:
            return await reader_identity(session, project_id, reader=name)

    async def name_holder(self, project_id: str, name: str) -> tuple[str, str] | None:
        """The session ID and kind of this name's row, if it exists."""
        holder = await self.name_record(project_id, name)
        return (holder.session_id, holder.kind) if holder is not None else None

    async def name_record(self, project_id: str, name: str) -> NameHolder | None:
        """Read the holder, kind and version a later claim must still match."""
        query = select(_NAME.session_id, _NAME.kind, _NAME.since).where(
            _NAME.project_id == project_id, _NAME.name == name,
        )
        async with get_session(self._db_url) as session:
            row = (await session.execute(query)).first()
        return NameHolder(row.session_id, row.kind, row.since) if row is not None else None

    async def by_task_prefix(self, project_id: str, prefix: str) -> list[ChannelSessionIdentity]:
        """Sessions with any active task ID starting with this lowercase prefix."""
        if not prefix:
            return []
        upper = prefix[:-1] + chr(ord(prefix[-1]) + 1)
        holders = select(_TASK.session_id).where(
            _TASK.project_id == project_id, _TASK.active.is_(True), _TASK.task_id >= prefix, _TASK.task_id < upper,
        )
        return await self._assembled(select(_ROW).where(_ROW.project_id == project_id, _ROW.session_id.in_(holders)))

    async def cc_sessions(self, project_id: str) -> list[str]:
        """The session ids of every Claude Code row of the project."""
        query = select(_ROW.session_id).where(
            _ROW.project_id == project_id, _ROW.harness == HarnessId.CLAUDE_CODE.value,
        )
        async with get_session(self._db_url) as session:
            return list((await session.execute(query)).scalars())

    async def _assembled(self, query) -> list[ChannelSessionIdentity]:
        """Rows of ``query`` with their names and tasks, newest first."""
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

    async def previous_name_holder(self, call: ChannelDeclaration) -> str | None:
        """Find the most recent handoff for a repeated claim without replaying the claim."""
        query = select(_CALL.from_session_id).where(
            _CALL.project_id == call.project_id, _CALL.session_id == call.session_id,
            _CALL.want_name == call.want_name, _CALL.state == ChannelDeclarationState.APPLIED,
            _CALL.from_session_id.is_not(None),
        ).order_by(_CALL.settled_at.desc(), _CALL.created_at.desc()).limit(1)
        async with get_session(self._db_url) as session:
            return await session.scalar(query)

    async def check_task_change(self, identity: ChannelSessionIdentity, change: TaskChange) -> bool:
        """Whether this change fits now. Settlement repeats the check under the write lock."""
        async with get_session(self._db_url) as session:
            return await _project_task_change(session, identity.session_id, change, utc_now()) != "task_limit"

    async def settle(self, plan: Settlement) -> ChannelDeclaration | SettleRetry:
        """Record one call and its changes atomically, returning the recorded outcome.

        The call key settles once, name and task clocks guard later declarations,
        and the name key and holder predicate arbitrate concurrent changes.
        "stale" / "taken" mean the rules must read the new state and decide again.
        """
        try:
            if plan.count_takeover_unread is not None:
                # The repository's counter shares this transaction through get_session.
                async with unit_of_work(begin_write, self._db_url):
                    return await self._settle(plan)
            return await self._settle(plan)
        except _SettleAbortedError as abort:
            return abort.result
        except IntegrityError:
            return "taken"  # A concurrent claimant got the name first (G1).

    async def _settle(self, plan: Settlement) -> ChannelDeclaration:
        async with get_session(self._db_url) as session:
            await begin_write(session)
            if plan.task is not None:
                plan = await _settle_task_plan(session, plan)
            if plan.name is not None:
                plan = await _snapshot_name_change(session, plan)
            await self._record_outcome(session, plan.call)
            await self._apply(session, plan)
        return plan.call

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

    async def _apply(self, session: AsyncSession, plan: Settlement) -> None:
        if plan.call.state != ChannelDeclarationState.APPLIED:
            return
        if plan.name is not None:
            await self._apply_name(session, plan)
        if plan.task is not None:
            await _apply_task_change(session, plan.call, plan.at, plan.task)

    async def _apply_name(self, session: AsyncSession, plan: Settlement) -> None:
        change = plan.name
        assert change is not None
        session_id, project_id, at = plan.call.session_id, plan.call.project_id, plan.at
        await _set_field(session, session_id, _ROW.name_applied_at, at,
                         {"name_applied_at": at, "updated_at": utc_now()})
        await session.execute(update(_NAME).where(
            _NAME.session_id == session_id, _NAME.kind == DECLARED, _NAME.name != change.name,
        ).values(kind=OLD, since=at))
        if not change.name:
            return
        holder = change.holder
        if holder is None:
            session.add(_NAME(project_id=project_id, name=change.name, session_id=session_id, kind=DECLARED, since=at))
            await session.flush()
            return
        kept = holder.kind == DECLARED and holder.session_id == session_id
        moved = await session.execute(update(_NAME).where(
            _NAME.project_id == project_id, _NAME.name == change.name, _NAME.kind == holder.kind,
            _NAME.session_id == holder.session_id, _NAME.since == holder.since,
        ).values(session_id=session_id, kind=DECLARED, since=holder.since if kept else at))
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

    async def codex_home_dir(self, session_id: str, *, host: tuple[int, float] | None = None) -> Path | None:
        """Read the latest root report, with its producer from the very same observation."""
        query = select(
            AgentModel.codex_home_dir, AgentModel.last_active_at,
            AgentModel.codex_host_pid, AgentModel.codex_host_started_at,
        ).where(
            AgentModel.role == LEADER_ROLE, AgentModel.session_id == session_id,
            AgentModel.harness == HarnessId.CODEX.value,
        ).order_by(AgentModel.last_active_at.desc().nulls_last())
        async with get_session(self._db_url) as session:
            rows = (await session.execute(query)).all()
        if not rows:
            return None
        latest = rows[0].last_active_at
        # A different process generation cannot supply the current host's home.
        # Old adapters without a verified producer still require a storage check.
        homes = {
            home for home, active_at, pid, started in rows
            if active_at == latest and home
            and (host is None or pid is None or started is None or host == (pid, started))
        }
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


async def reader_identity(
    session: AsyncSession, project_id: str, *, reader: str = "", session_id: str = "",
) -> ChannelSessionIdentity | None:
    """Find a reader by any held name, or by session ID, using the caller's transaction."""
    query = select(_ROW).where(_ROW.project_id == project_id)
    if reader:
        query = query.join(_NAME, and_(_NAME.project_id == _ROW.project_id, _NAME.session_id == _ROW.session_id))
        query = query.where(_NAME.name == reader)
    elif session_id:
        query = query.where(_ROW.session_id == session_id)
    else:
        return None
    found = await _assemble(session, query)
    return found[0] if found else None


async def _assemble(session: AsyncSession, query) -> list[ChannelSessionIdentity]:
    """Read identities and batch their held names and active task IDs."""
    rows = list((await session.execute(query.order_by(_ROW.created_at.desc(), _ROW.session_id))).scalars())
    if not rows:
        return []
    ids = [row.session_id for row in rows]
    names = (await session.execute(select(_NAME.session_id, _NAME.kind, _NAME.name).where(
        _NAME.session_id.in_(ids),
    ).order_by(_NAME.name))).all()
    tasks = (await session.execute(select(_TASK.session_id, _TASK.task_id).where(
        _TASK.session_id.in_(ids), _TASK.active.is_(True),
    ).order_by(_TASK.applied_at, _TASK.task_id))).all()
    current: dict[str, dict[str, str]] = defaultdict(dict)
    old: dict[str, list[str]] = defaultdict(list)
    active: dict[str, list[str]] = defaultdict(list)
    for session_id, kind, name in names:
        if kind == OLD:
            old[session_id].append(name)
        else:
            current[session_id][kind] = name
    for session_id, task_id in tasks:
        active[session_id].append(task_id)
    return [
        row.to_pydantic(
            base_name=current[row.session_id].get(BASE, ""),
            declared_name=current[row.session_id].get(DECLARED),
            old_names=tuple(old[row.session_id]),
            task_ids=tuple(active[row.session_id]),
        )
        for row in rows
    ]


def _with_details(call: ChannelDeclaration, **values: object) -> ChannelDeclaration:
    details = call.details or ChannelDeclarationDetails()
    return call.model_copy(update={"details": details.model_copy(update=values)})


async def _snapshot_name_change(session: AsyncSession, plan: Settlement) -> Settlement:
    """Capture the names and transferred mail at the same point as the claim."""
    change = plan.name
    assert change is not None
    names = dict((await session.execute(select(_NAME.kind, _NAME.name).where(
        _NAME.session_id == plan.call.session_id, _NAME.kind.in_((BASE, DECLARED)),
    ))).all())
    previous = names.get(DECLARED) or names[BASE]
    current = change.name or names[BASE]
    if previous == current:
        return plan
    call = _with_details(plan.call, previous_name=previous, new_name=current)
    if plan.count_takeover_unread is not None:
        assert change.holder is not None
        call = _with_details(call, takeover_from_old_name=change.holder.kind == OLD,
                             takeover_unread=await plan.count_takeover_unread())
    released = plan.released
    if released is not None:
        base = await session.scalar(select(_NAME.name).where(
            _NAME.session_id == released.session_id, _NAME.kind == BASE,
        ))
        released = _with_details(released, previous_name=change.name, new_name=base)
    return replace(plan, call=call, released=released)


async def _project_task_change(
    session: AsyncSession, session_id: str, change: TaskChange, at: datetime,
) -> _TaskProjection | Literal["task_limit"]:
    """Keep newer mutations and compute the resulting active set and its changes."""
    cutoff = await session.scalar(select(_ROW.task_applied_at).where(_ROW.session_id == session_id))
    if cutoff is not None and at <= cutoff:
        return _TaskProjection(TaskChange())
    query = select(_TASK.task_id, _TASK.active, _TASK.applied_at).where(
        _TASK.session_id == session_id,
        or_(_TASK.active.is_(True), _TASK.task_id.in_(change.add + change.drop)),
    )
    rows = (await session.execute(query)).all()
    newer = {task_id for task_id, _, applied_at in rows if applied_at >= at}
    add = tuple(task_id for task_id in change.add if task_id not in newer)
    drop = tuple(task_id for task_id in change.drop if task_id not in newer)
    before = {task_id for task_id, enabled, _ in rows if enabled}
    active = before & newer if change.clear else set(before)
    active.difference_update(drop)
    active.update(add)
    if len(active) > MAX_CHANNEL_TASKS:
        return "task_limit"
    return _TaskProjection(
        change=TaskChange(add=add, drop=drop, clear=change.clear),
        added=tuple(task_id for task_id in add if task_id not in before),
        dropped=tuple(sorted(before - active)),
        count=len(active),
    )


async def _settle_task_plan(session: AsyncSession, plan: Settlement) -> Settlement:
    """Finish the task part using the snapshot protected by the settlement's write lock."""
    assert plan.task is not None
    projection = await _project_task_change(session, plan.call.session_id, plan.task, plan.at)
    if projection == "task_limit":
        call = plan.call.model_copy(update={
            "state": ChannelDeclarationState.REJECTED, "reason": ChannelClaimRejection.TASK_INVALID,
            "problem": projection, "from_session_id": None,
        })
        return Settlement(call=call, at=plan.at)
    task = projection.change
    if not (task.add or task.drop or task.clear):
        superseded = ",".join(filter(None, (plan.call.superseded, "task")))
        update_call: dict[str, object] = {"superseded": superseded}
        if plan.name is None:
            update_call.update(state=ChannelDeclarationState.SUPERSEDED, told_at=plan.at)
        return replace(plan, call=plan.call.model_copy(update=update_call), task=None)
    call = _with_details(
        plan.call, added_task_ids=projection.added, dropped_task_ids=projection.dropped, task_count=projection.count,
    )
    return replace(plan, call=call, task=task)


async def _apply_task_change(
    session: AsyncSession, call: ChannelDeclaration, at: datetime, change: TaskChange,
) -> None:
    """Persist additions and tombstones; the clear time also guards tasks never linked before."""
    session_id, project_id = call.session_id, call.project_id
    if change.clear:
        await _set_field(session, session_id, _ROW.task_applied_at, at,
                         {"task_applied_at": at, "updated_at": utc_now()})
        await session.execute(update(_TASK).where(
            _TASK.session_id == session_id, _TASK.applied_at < at, _TASK.task_id.not_in(change.add),
        ).values(active=False, applied_at=at, source="declared"))
    else:
        await session.execute(update(_ROW).where(_ROW.session_id == session_id).values(updated_at=utc_now()))

    values = [
        {"session_id": session_id, "task_id": task_id, "project_id": project_id,
         "active": active, "applied_at": at, "source": "declared"}
        for tasks, active in ((change.add, True), (change.drop, False)) for task_id in tasks
    ]
    if values:
        insert = sqlite_insert(_TASK)
        await session.execute(insert.on_conflict_do_update(
            index_elements=[_TASK.session_id, _TASK.task_id],
            set_={"active": insert.excluded.active, "applied_at": at, "source": "declared"},
            where=_TASK.applied_at < at,
        ), values)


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
        "add_tasks": call.add_tasks, "drop_tasks": call.drop_tasks,
        "details": call.details.model_dump(mode="json") if call.details is not None else None,
        "state": call.state.value,
        "reason": call.reason.value if call.reason else "", "problem": call.problem, "holder": call.holder[:64],
        "from_session_id": call.from_session_id, "superseded": call.superseded,
        "started_at": call.started_at, "settled_at": call.settled_at, "told_at": call.told_at,
        "created_at": call.created_at,
    }
