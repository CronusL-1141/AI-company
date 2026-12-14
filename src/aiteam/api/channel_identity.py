"""Channel identity rules: what a session is called on the channels, and who holds a name.

Every main session of a registered project gets a **base name** at its first
observed activity: host, project folder and a stretch of the session id
(``cc-ai-team-os-3ca3``). It is unique in the project, never changes and never
passes on. A session may declare a new current name through channel_identity.
Its earlier names stay with its inbox until another session claims them. The
same tool adds or drops tasks of the project's wall. The observed completion of
the tool call settles a declaration (aiteam.api.channel_identity_observer).

A current name held by another session passes on only once that session is
absent. A name that the holder renamed away can be claimed at once. Multiple
sessions may link the same task.

How a call is settled: the rules below decide outside any transaction (who holds
the name, whether that session is there, which task is meant), and the store
writes the decision in one transaction whose every guard is a condition of its
SQL (aiteam.storage.channel_identities). When the state moved in between, the
call is decided again.

Read watermarks remain keyed by the mentioned name, so a session that declares a
name a gone session held continues where that name stood. This module never
writes them (machine check I26, item 7).
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from pathlib import PurePosixPath
from typing import Literal

from sqlalchemy.exc import SQLAlchemyError

from aiteam.api import codex_views, session_presence
from aiteam.storage.channel_identities import (
    BASE,
    DECLARED,
    ChannelIdentityStore,
    NameChange,
    Settlement,
    TaskChange,
)
from aiteam.storage.repository import StorageRepository, is_full_uuid, is_uuid_prefix
from aiteam.storage.session_launches import SessionLaunchStore
from aiteam.types import (
    MAX_CHANNEL_TASKS,
    SHARED_NAMES,
    TASK_MENTION_PREFIX,
    ChannelClaimRejection,
    ChannelDeclaration,
    ChannelDeclarationState,
    ChannelPresence,
    ChannelSessionIdentity,
    HarnessId,
)

logger = logging.getLogger(__name__)

NAME_PATTERN = re.compile(r"[A-Za-z0-9_\-]{1,64}")
# Longest argument of a channel_identity call kept as given (aiteam.storage.models
# sizes the declaration table's columns to it); anything longer fails every check.
MAX_ARGUMENT_CHARS = 1024
_HOST_LABEL = {HarnessId.CLAUDE_CODE: "cc", HarnessId.CODEX: "codex"}
_SLUG_CHARS = 24
_SLUG_FALLBACK = "project"
# Base-name suffix lengths tried in turn; the last one is the session's whole id.
_SUFFIX_LENGTHS = (4, 8)
# A call whose state keeps moving under it is decided this many times at most.
_SETTLE_ROUNDS = 3

NameProblem = Literal["format", "shared_name", "task_prefix", "base_name"]
TaskProblem = Literal["malformed", "no_project", "not_found", "prefix_shared", "task_limit", "task_conflict"]

# Why a declaration does not take effect, one sentence per problem, for the model's
# confirmation and the check's answer. {wanted}: the name or task asked for (only
# when it is a well-formed token); {holder}: a base name.
PROBLEM_TEXT: Mapping[str, tuple[str, str]] = {
    "format": ("名字只能用字母、数字、连字符、下划线，1 到 64 个字符",
               "a name is 1 to 64 letters, digits, '-' and '_'"),
    "shared_name": ("leader-cc、leader-codex 是共享名，只作兼容，不能声明",
                    "leader-cc and leader-codex are shared names, kept for compatibility, never declared"),
    "task_prefix": ("会话名不能以 task- 开头", "session names cannot start with task-"),
    "base_name": ("它是一个会话的基础名，基础名不转让", "it is a session's base name, and base names never pass on"),
    "malformed": ("任务要写任务 id 或至少 8 位前缀", "a task is its id or a prefix of 8+ characters"),
    "no_project": ("任务只在项目内有效", "a task only means something within a project"),
    "not_found": ("本项目任务墙上没有这个任务", "no such task on this project's wall"),
    "prefix_shared": ("这个前缀匹配多个任务，请写更长的前缀或完整 id",
                      "the prefix matches multiple tasks; use a longer prefix or the full ID"),
    "task_limit": (f"每个会话最多负责 {MAX_CHANNEL_TASKS} 个任务，请先撤掉不再负责的任务",
                   f"a session can hold up to {MAX_CHANNEL_TASKS} tasks; drop tasks you no longer handle first"),
    "task_conflict": ("同一个任务不能同时追加和撤掉", "a task cannot be added and dropped in the same declaration"),
    "project_mismatch": ("这次调用传了一个不是本会话所属的项目", "the call named a project this session is not in"),
    "name_held": ("本项目在场的会话 {holder} 正持有它", "{holder}, a present session of this project, holds it"),
    "name_unconfirmed": ("持有它的会话 {holder} 现在无法确认是否已离场（可能是 API 重启后它还没活动过）；"
                         "它活动后会判明，12 小时没有活动后可以接手",
                         "its holder {holder} cannot be confirmed gone right now (perhaps it has not been active "
                         "since the API restarted); that clears once it is active, or after 12 hours without "
                         "activity"),
}


# ---------------------------------------------------------------- names


def _slug(folder: str) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", folder.lower()).strip("-")
    return text[:_SLUG_CHARS].rstrip("-") or _SLUG_FALLBACK


def _distinguishing_digits(session_id: str) -> str:
    """The session id's characters, the ones that tell sessions apart first.

    A Codex thread id is a version-7 UUID: its first 12 hex digits are a millisecond
    clock, so the first 8 are the same for every thread opened within about a
    minute, and its last group is random. A Claude Code session id is a version-4
    UUID, random from the start. Either way the whole id follows, so the longest
    suffix is unique.
    """
    try:
        parsed = uuid.UUID(session_id)
    except ValueError:
        return re.sub(r"[^a-z0-9]", "", session_id.lower())
    digits = parsed.hex
    return digits[20:] + digits[:20] if parsed.version == 7 else digits


def base_name_candidates(harness: HarnessId, project_root: str, session_id: str) -> list[str]:
    """Base names to try in order: 4, then 8 characters of the id, then all of it."""
    folder = PurePosixPath(project_root.replace("\\", "/").rstrip("/")).name
    head = f"{_HOST_LABEL[harness]}-{_slug(folder)}-"
    digits = _distinguishing_digits(session_id)
    lengths = [n for n in _SUFFIX_LENGTHS if n < len(digits)] + [len(digits)]
    return [head + digits[:n] for n in lengths if digits]


def shared_name_of(harness: HarnessId) -> str:
    """The shared name a host's sessions read, the one its unread hook passes; empty for another host."""
    return next((name for name, host in SHARED_NAMES.items() if host == harness), "")


def name_problem(name: str) -> NameProblem | None:
    """Why ``name`` cannot be declared, judged from its spelling alone; None when it can."""
    if not NAME_PATTERN.fullmatch(name):
        return "format"
    if name.lower() in SHARED_NAMES:
        return "shared_name"
    if name.lower().startswith(TASK_MENTION_PREFIX):
        return "task_prefix"
    return None


_LEFT_OUT = {"zh": "（格式不合规，已略去）", "en": "(malformed, left out)"}


def shown(wanted: str | None, language: str = "zh") -> str:
    """A requested name or task as it may be shown back: well-formed tokens only."""
    return wanted if wanted and NAME_PATTERN.fullmatch(wanted) else _LEFT_OUT.get(language, _LEFT_OUT["en"])


async def ensure_identity(
    store: ChannelIdentityStore, *, session_id: str, harness: HarnessId, project_id: str,
    project_root: str, cwd: str,
) -> ChannelSessionIdentity | None:
    """The session's row, created with the first base name nobody in the project has.

    Each candidate is tried by inserting it: the name table's key turns a name in use
    away, whoever took it and however recently.
    """
    for name in base_name_candidates(harness, project_root, session_id):
        identity = ChannelSessionIdentity(session_id=session_id, harness=harness, project_id=project_id,
                                          cwd=cwd, base_name=name)
        if await store.create(identity) != "taken":
            return await store.get(session_id)
    logger.warning("no free channel base name for session %s in project %s", session_id[:8], project_id[:8])
    return None


# ---------------------------------------------------------------- tasks


@dataclass(frozen=True)
class TaskRef:
    """A task a session can link to its name on the project wall."""

    id: str
    title: str


async def resolve_task(repo: StorageRepository, project_id: str, reference: str) -> TaskRef | TaskProblem:
    """Resolve a task of this project's wall by its full ID or a unique 8+ character prefix."""
    if not project_id:
        return "no_project"
    ref = reference.strip().lower().removeprefix(TASK_MENTION_PREFIX)
    scoped = StorageRepository(repo.db_url, project_scope=project_id)
    if not (is_full_uuid(ref) or is_uuid_prefix(ref)):
        return "malformed"
    candidates = await scoped.find_task_prefix_candidates(ref)
    if not candidates:
        return "not_found"
    if len(candidates) > 1:
        return "prefix_shared"
    return TaskRef(id=candidates[0]["id"], title=candidates[0]["title"] or "")


async def task_change_for(
    repo: StorageRepository, project_id: str, *, identity: ChannelSessionIdentity | None = None,
    task_id: str | None = None, add_tasks: list[str] | None = None, drop_tasks: list[str] | None = None,
) -> TaskChange | TaskProblem | None:
    """Resolve a declaration's task arguments once, for either check or settlement.

    With an identity, also check the current task count. This is advisory: the
    write transaction checks its own count after excluding superseded changes.
    """
    change = await _resolve_task_change(repo, project_id, task_id, add_tasks, drop_tasks)
    if not isinstance(change, TaskChange):
        return change
    if identity is None:
        return "task_limit" if len(change.add) > MAX_CHANNEL_TASKS else change
    fits = await ChannelIdentityStore(repo.db_url).check_task_change(identity, change)
    return change if fits else "task_limit"


async def _resolve_task_change(
    repo: StorageRepository, project_id: str, task_id: str | None,
    add_tasks: list[str] | None, drop_tasks: list[str] | None,
) -> TaskChange | TaskProblem | None:
    add = list(add_tasks or [])
    drop = drop_tasks or []
    if task_id:
        add.append(task_id)
    clear = task_id == ""
    if not (add or drop or clear):
        return None

    resolved: dict[str, str] = {}
    for ref in dict.fromkeys(add + drop):
        found = await resolve_task(repo, project_id, ref)
        if isinstance(found, str):
            return found
        resolved[ref] = found.id
    add_ids = tuple(dict.fromkeys(resolved[ref] for ref in add))
    drop_ids = tuple(dict.fromkeys(resolved[ref] for ref in drop))
    if set(add_ids).intersection(drop_ids):
        return "task_conflict"
    return TaskChange(add=add_ids, drop=drop_ids, clear=clear)


# ---------------------------------------------------------------- project windows


async def _bound_roots(windows: codex_views.WindowSnapshot, project_id: str,
                       launches: SessionLaunchStore) -> codex_views.WindowSnapshot:
    """A launch belongs to its first arrived root, even if the TUI later switches threads."""
    roots = {view.thread_id for view in windows.windows if view.shared_socket and view.thread_id}
    if not roots:
        return windows
    arrived = await launches.for_sessions(roots)
    views = []
    for view in windows.windows:
        if view.shared_socket:
            owner = arrived.get(view.thread_id) if view.thread_id else None
            if (not owner or owner.id != view.launch_id or owner.project_id != project_id or owner.host != "codex"):
                view = replace(view, thread_id=None, shared_socket=None, shared_socket_files=(),
                               reason="unconfirmed_launch_root")
        views.append(view)
    return replace(windows, windows=tuple(views))


async def project_presence(
    repo: StorageRepository, store: ChannelIdentityStore, project_id: str, *, now: datetime | None = None,
) -> session_presence.Presence:
    """Observe a window before its first hook, allocating the same permanent base name.

    A daemon's working folder is not a client's. Do not claim a process's
    subthreads or move a session out of the project it was first seen in.
    """
    presence = await session_presence.project(store, project_id, now=now)
    if not presence.windows.windows:
        return presence
    thread_ids = {sid for v in presence.windows.windows for sid in (v.thread_id, v.tab_thread_id) if sid}
    known = {row.session_id: row for row in await store.get_many(thread_ids)}
    projects = await repo.list_projects()
    scoped = await asyncio.to_thread(codex_views.in_project, presence.windows, known, projects, project_id)
    scoped = await _bound_roots(scoped, project_id, SessionLaunchStore(repo.db_url))
    root = next((p.root_path for p in projects if p.id == project_id), None)
    if root:
        for view in scoped.windows:
            sid = view.thread_id
            if sid and sid not in known and view.cwd and codex_views.selected(scoped, sid):
                await ensure_identity(store, session_id=sid, harness=HarnessId.CODEX, project_id=project_id,
                                      project_root=root, cwd=str(view.cwd))
    return replace(presence, windows=scoped)


# ---------------------------------------------------------------- declarations


def wanted(arguments: Mapping[str, object], key: str) -> str | None:
    """One argument of a channel_identity call: None when left out, else its text.

    A value that is not a string, or longer than MAX_ARGUMENT_CHARS, cannot be a
    name, a task or a project; it is replaced by a token that fails every check.
    The token, not the value, is what a call's start keeps, so a completion settled
    from it is judged exactly as one that carried the value.
    """
    value = arguments.get(key)
    if value is None:
        return None
    return _wanted_text(value)


def _wanted_text(value: object) -> str:
    if not isinstance(value, str):
        return f"<{type(value).__name__}>"
    return value if len(value) <= MAX_ARGUMENT_CHARS else "<too long>"


def _wanted_tasks(arguments: Mapping[str, object], key: str) -> list[str] | None:
    """Keep the ordered arguments, replacing malformed entries with invalid ID tokens."""
    value = arguments.get(key)
    if value is None:
        return None
    if not isinstance(value, list):
        return [f"<{type(value).__name__}>"]
    return [_wanted_text(item) for item in value]


def declaration(identity: ChannelSessionIdentity, arguments: Mapping[str, object], *, call_id: str | None,
                started_at: datetime | None = None) -> ChannelDeclaration:
    """A channel_identity call of this session as recorded, before its outcome is known."""
    project = arguments.get("project_id")
    return ChannelDeclaration(
        session_id=identity.session_id, project_id=identity.project_id, call_id=call_id,
        want_name=wanted(arguments, "name"), want_task=wanted(arguments, "task_id"),
        add_tasks=_wanted_tasks(arguments, "add_tasks"), drop_tasks=_wanted_tasks(arguments, "drop_tasks"),
        want_project=wanted(arguments, "project_id") if isinstance(project, str) else "",
        state=ChannelDeclarationState.PENDING, started_at=started_at,
    )


@dataclass(frozen=True)
class NamesTouched:
    """Sessions and names whose open mention notices a committed change may affect."""

    project_id: str
    session_ids: tuple[str, ...]


async def settle(repo: StorageRepository, identity: ChannelSessionIdentity, call: ChannelDeclaration, *,
                 at: datetime) -> NamesTouched | None:
    """Decide one completed channel_identity call and record its outcome (once per call).

    Returns what the call touched when it set a name or a task and took effect;
    None for a call that only asked for the session's names, or did not apply.
    """
    store = ChannelIdentityStore(repo.db_url)
    for _ in range(_SETTLE_ROUNDS):
        current = await store.get(identity.session_id)
        if current is None:
            return None
        plan = await _decide(repo, store, current, call.model_copy(update={"settled_at": at}), at)
        outcome = await store.settle(plan)
        if isinstance(outcome, ChannelDeclaration):
            return await names_touched(store, outcome)
        if outcome == "already" and call.call_id is not None:
            recorded = await store.declaration(call.session_id, call.call_id)
            return await names_touched(store, recorded) if recorded is not None else None
    logger.warning("channel_identity call of session %s kept moving; left unsettled", identity.session_id[:8])
    return None


def _asks_for_tasks(call: ChannelDeclaration) -> bool:
    return call.want_task is not None or bool(call.add_tasks or call.drop_tasks)


async def names_touched(store: ChannelIdentityStore, call: ChannelDeclaration) -> NamesTouched | None:
    """Notice targets from the committed outcome, also on duplicate completion."""
    if call.state != ChannelDeclarationState.APPLIED:
        return None
    stale = call.superseded.split(",")
    name_changed = call.want_name is not None and "name" not in stale
    tasks_changed = _asks_for_tasks(call) and "task" not in stale
    if not (name_changed or tasks_changed):
        return None
    previous = call.from_session_id
    if name_changed and call.want_name and not previous and not (call.details and call.details.new_name):
        # Reasserting an unchanged name can repair a failed notice refresh after a transfer.
        previous = await store.previous_name_holder(call)
    sessions = (call.session_id, previous) if previous else (call.session_id,)
    return NamesTouched(call.project_id, sessions)


@dataclass(frozen=True)
class _Refusal:
    reason: ChannelClaimRejection
    problem: str
    holder: str = ""


async def _decide(repo: StorageRepository, store: ChannelIdentityStore, identity: ChannelSessionIdentity,
                  call: ChannelDeclaration, at: datetime) -> Settlement:
    """The outcome of one call against the state now; nothing is written here."""
    asked_name, asked_tasks = call.want_name is not None, _asks_for_tasks(call)
    stale = [field for field, asked, applied in (
        ("name", asked_name, identity.name_applied_at), ("task", asked_tasks, identity.task_applied_at),
    ) if asked and applied is not None and at <= applied]
    call = call.model_copy(update={"superseded": ",".join(stale)})
    set_name = asked_name and "name" not in stale
    set_task = asked_tasks and "task" not in stale
    if stale and not (set_name or set_task):
        return Settlement(call=call.model_copy(update={"state": ChannelDeclarationState.SUPERSEDED, "told_at": at}),
                          at=at)

    def refused(refusal: _Refusal) -> Settlement:
        return Settlement(call=call.model_copy(update={
            "state": ChannelDeclarationState.REJECTED, "reason": refusal.reason, "problem": refusal.problem,
            "holder": refusal.holder}), at=at)

    if call.want_project and call.want_project != identity.project_id:
        return refused(_Refusal(ChannelClaimRejection.PROJECT_MISMATCH, "project_mismatch"))
    name = await _name_change(store, identity, call.want_name) if call.want_name is not None and set_name else None
    if isinstance(name, _Refusal):
        return refused(name)
    task = None
    if set_task:
        task = await _resolve_task_change(repo, identity.project_id, call.want_task, call.add_tasks, call.drop_tasks)
        if isinstance(task, str):
            return refused(_Refusal(ChannelClaimRejection.TASK_INVALID, task))
    holder = name.holder if name is not None else None
    applied = call.model_copy(update={"state": ChannelDeclarationState.APPLIED})
    if name is None or holder is None or holder.session_id == identity.session_id:
        return Settlement(call=applied, at=at, name=name, task=task)
    released = None
    if holder.kind == DECLARED:
        released = ChannelDeclaration(session_id=holder.session_id, project_id=identity.project_id,
                                      want_name=name.name, state=ChannelDeclarationState.RELEASED,
                                      holder=identity.base_name, settled_at=at)
    return Settlement(
        call=applied.model_copy(update={"from_session_id": holder.session_id}),
        at=at, name=name, task=task, released=released,
        count_takeover_unread=partial(_count_takeover_unread, repo, identity.project_id, name.name),
    )


async def _count_takeover_unread(repo: StorageRepository, project_id: str, name: str) -> int | None:
    try:
        channels, truncated = await repo.count_channel_unread(name, project_id)
    except SQLAlchemyError:
        logger.warning("could not count unread messages for a transferred channel name", exc_info=True)
        return None
    return None if truncated else sum(channel["count"] for channel in channels)


async def _name_change(store: ChannelIdentityStore, identity: ChannelSessionIdentity,
                       name: str) -> NameChange | _Refusal:
    """What declaring ``name`` does to the session's declared name, or why it cannot."""
    if name in ("", identity.base_name):
        return NameChange()
    problem = name_problem(name)
    if problem is not None:
        return _Refusal(ChannelClaimRejection.NAME_INVALID, problem)
    holder = await store.name_record(identity.project_id, name)
    if holder is None:
        return NameChange(name)
    if holder.kind == BASE:
        return _Refusal(ChannelClaimRejection.NAME_INVALID, "base_name")
    if holder.kind != DECLARED or holder.session_id == identity.session_id:
        return NameChange(name, holder)
    other = await store.get(holder.session_id)
    if other is None:
        return NameChange(name, holder)
    state = await session_presence.of(store, other)
    if state == ChannelPresence.PRESENT:
        return _Refusal(ChannelClaimRejection.NAME_HELD, "name_held", other.name)
    if state == ChannelPresence.UNKNOWN:
        return _Refusal(ChannelClaimRejection.NAME_UNCONFIRMED, "name_unconfirmed", other.name)
    return NameChange(name, holder)
