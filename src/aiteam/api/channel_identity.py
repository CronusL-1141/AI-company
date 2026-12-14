"""Channel identity rules: what a session is called on the channels, and who holds a name.

Every main session of a registered project gets a **base name** at its first
observed activity: host, project folder and a stretch of the session id
(``cc-ai-team-os-3ca3``). It is unique in the project, never changes and never
passes on. A session may also **declare** a name (``pe2-review``) and a task of
the project's task wall, mentioned as ``task-<first 8 characters of its id>``,
through channel_identity. Declarations take effect when the hook observes the
call completing (aiteam.api.channel_identity_observer), because the server cannot
tell a Codex thread from its MCP request.

A declared name has one holder in the project: asked for while a present session
holds it, or one that cannot be confirmed gone, the declaration does not take
effect; held by a session that is gone, it passes on to the one declaring it. A
task may be declared by several sessions. The shared names ``leader-cc`` and
``leader-codex`` stay as they are, for compatibility, and cannot be declared.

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
from pathlib import PurePosixPath
from typing import Literal

from aiteam.api import codex_views, session_presence
from aiteam.storage.channel_identities import DECLARED, ChannelIdentityStore, NameChange, Settlement, TaskChange
from aiteam.storage.repository import StorageRepository, is_full_uuid, is_uuid_prefix
from aiteam.storage.session_launches import SessionLaunchStore
from aiteam.sync import context as sync_context
from aiteam.types import (
    TASK_MENTION_ID_CHARS,
    TASK_MENTION_PREFIX,
    ChannelClaimRejection,
    ChannelDeclaration,
    ChannelDeclarationState,
    ChannelPresence,
    ChannelSessionIdentity,
    HarnessId,
    mention_target,
    task_mention,
)

logger = logging.getLogger(__name__)

# The shared reader names each host's unread hook registers (install.py for Claude
# Code, the Codex adapter's surface for Codex): kept for compatibility, never declared.
SHARED_NAMES: Mapping[str, HarnessId] = {
    "leader-cc": HarnessId.CLAUDE_CODE,
    "leader-codex": HarnessId.CODEX,
}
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
TaskProblem = Literal["malformed", "no_project", "not_found", "prefix_shared"]

# Why a declaration does not take effect, one sentence per problem, for the model's
# confirmation and the check's answer. {wanted}: the name or task asked for (only
# when it is a well-formed token); {holder}: a base name.
PROBLEM_TEXT: Mapping[str, tuple[str, str]] = {
    "format": ("名字只能用字母、数字、连字符、下划线，1 到 64 个字符",
               "a name is 1 to 64 letters, digits, '-' and '_'"),
    "shared_name": ("leader-cc、leader-codex 是共享名，只作兼容，不能声明",
                    "leader-cc and leader-codex are shared names, kept for compatibility, never declared"),
    "task_prefix": ("以 task- 开头的名字留给任务点名", "names starting with task- are kept for task mentions"),
    "base_name": ("它是一个会话的基础名，基础名不转让", "it is a session's base name, and base names never pass on"),
    "malformed": ("任务要写任务 id 或至少 8 位前缀", "a task is its id or a prefix of 8+ characters"),
    "no_project": ("任务只在项目内有效", "a task only means something within a project"),
    "not_found": ("本项目任务墙上没有这个任务", "no such task on this project's wall"),
    "prefix_shared": ("这个任务的前 8 位与本项目另一个任务相同，目前无法用 task- 点名区分它们",
                      "this task's first 8 characters are another task's too, so task- mentions cannot tell "
                      "them apart"),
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
    """A task of the project's wall a session can declare, and how it is mentioned."""

    id: str
    title: str

    @property
    def mention(self) -> str:
        return task_mention(self.id)


async def resolve_task(repo: StorageRepository, project_id: str, reference: str) -> TaskRef | TaskProblem:
    """The project's task a reference names (a whole id, or a prefix of 8+ characters).

    A leading ``task-`` is accepted. The task's 8-character prefix must name it
    alone in the project, since that prefix is how it is mentioned.
    """
    if not project_id:
        return "no_project"
    ref = reference.strip().lower().removeprefix(TASK_MENTION_PREFIX)
    scoped = StorageRepository(repo.db_url, project_scope=project_id)
    if is_full_uuid(ref):
        task = await scoped.get_task(ref, include_memos=False)
        if task is None or task.project_id != project_id:
            return "not_found"
        found = TaskRef(id=task.id, title=task.title or "")
    elif is_uuid_prefix(ref):
        candidates = await scoped.find_task_prefix_candidates(ref)
        if not candidates:
            return "not_found"
        if len(candidates) > 1:
            return "prefix_shared"  # a prefix of 8+ characters: the tasks share their mention
        found = TaskRef(id=candidates[0]["id"], title=candidates[0]["title"] or "")
    else:
        return "malformed"
    if len(await scoped.find_task_prefix_candidates(found.id[:TASK_MENTION_ID_CHARS])) > 1:
        return "prefix_shared"
    return found


class MentionError(ValueError):
    """A mention the channel refuses to store (a task mention that names no single task)."""


def _task_reference(mention: str) -> str | None:
    """The task part of ``task-...`` (with or without one ``@``), or None for any other mention."""
    bare = mention_target(mention)
    return bare[len(TASK_MENTION_PREFIX):] if bare.lower().startswith(TASK_MENTION_PREFIX) else None


async def normalize_mentions(repo: StorageRepository, project_id: str | None, mentions: list[str]) -> list[str]:
    """Mentions as stored: every ``task-<id or prefix>`` becomes ``task-<first 8 characters>``.

    Raises MentionError when a task mention names no task of the message's project,
    or more than one. Other mentions pass through unchanged.
    """
    normalized = []
    for mention in mentions:
        reference = _task_reference(mention)
        if reference is None:
            normalized.append(mention)
            continue
        found = await resolve_task(repo, project_id or "", reference)
        if not isinstance(found, TaskRef):
            raise MentionError(f"点名 {mention} 不能存：{PROBLEM_TEXT[found][0]}")
        normalized.append(mention[: len(mention) - len(mention_target(mention))] + found.mention)
    return normalized


# ---------------------------------------------------------------- holders


@dataclass(frozen=True)
class Address:
    """What a mention names: a session's name, a task, or a shared name."""

    mention: str
    name: str
    kind: Literal["name", "task", "shared"]


def address_of(mention: str) -> Address:
    """Classify a stored mention (one ``@`` is dropped, as the unread count does)."""
    name = mention_target(mention)
    if name in SHARED_NAMES:
        return Address(mention, name, "shared")
    if _task_reference(mention) is not None:
        return Address(mention, name.lower(), "task")
    return Address(mention, name, "name")


async def holders(
    store: ChannelIdentityStore, project_id: str, address: Address, presence: session_presence.Presence,
) -> list[tuple[ChannelSessionIdentity, ChannelPresence]]:
    """The sessions holding the address, each with its presence.

    A shared name is held by the sessions of its host that declared nothing; only
    those that may be there are listed (sessions gone long ago would be every one ever).
    """
    if address.kind == "shared":
        rows = await store.get_many(presence.active_ids(), project_id=project_id)
        harness = SHARED_NAMES[address.name]
        rows = [row for row in rows if row.harness == harness and row.answers_shared_name
                and presence.state(row) != ChannelPresence.ABSENT]
    elif address.kind == "task":
        rows = await store.by_task_prefix(project_id, address.name[len(TASK_MENTION_PREFIX):])
    else:
        row = await store.by_name(project_id, address.name)
        rows = [row] if row is not None else []
    return [(row, presence.state(row)) for row in rows]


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


def unidentified_codex_holder(address: Address, presence: session_presence.Presence) -> bool:
    """A generic Codex mention may belong to an interface with no observable address."""
    return SHARED_NAMES.get(address.name) == HarnessId.CODEX and any(
        not view.thread_id and view.reason != "vscode_unclassified_panel" for view in presence.windows.windows
    )


async def unheld_mentions(repo: StorageRepository, project_id: str | None, mentions: list[str]) -> list[dict]:
    """The mentions of a message nobody present answers to right now, with why.

    Not a delivery result: the message is stored either way. Only on a standalone
    node, where the identity table holds every session the mention could mean.
    """
    if not project_id or not mentions or sync_context.node_id():
        return []
    store = ChannelIdentityStore(repo.db_url)
    presence = await project_presence(repo, store, project_id)
    unheld = []
    for mention in dict.fromkeys(mentions):
        address = address_of(mention)
        if codex_views.is_window_handle(presence.windows, address.name):
            unheld.append({"mention": mention, "kind": address.kind, "status": "holder_unknown",
                           "explain": "窗口编号只用于显示。当前线程未确认时不推送，请按花名册中的会话名点名。"})
            continue
        states = {state for _, state in await holders(store, project_id, address, presence)}
        if ChannelPresence.PRESENT in states:
            continue
        if ChannelPresence.UNKNOWN in states or (not states and unidentified_codex_holder(address, presence)):
            status = "holder_unknown"
        else:
            status = "holder_absent" if states else "no_holder"
        unheld.append({"mention": mention, "kind": address.kind, "status": status,
                       "explain": _UNHELD_EXPLAIN[(address.kind, status)]})
    return unheld


_UNHELD_EXPLAIN: Mapping[tuple[str, str], str] = {
    ("name", "no_holder"): "没有会话持有这个名字；对方可以用 channel_identity 声明它",
    ("name", "holder_absent"): "持有这个名字的会话现在不在场；它回来后能读到",
    ("name", "holder_unknown"): "持有这个名字的会话现在无法确认是否在场（可能是 API 重启后它还没活动过）",
    ("task", "no_holder"): "没有会话声明这个任务",
    ("task", "holder_absent"): "声明这个任务的会话现在都不在场",
    ("task", "holder_unknown"): "声明这个任务的会话现在都无法确认是否在场",
    ("shared", "no_holder"): "这个宿主没有在场的、既没声明名字也没声明任务的会话",
    # Only sessions that may be there are listed for a shared name, so it is never "absent".
    ("shared", "holder_unknown"): "这个宿主里既没声明名字也没声明任务的会话，现在都无法确认是否在场",
}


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
    if not isinstance(value, str):
        return f"<{type(value).__name__}>"
    return value if len(value) <= MAX_ARGUMENT_CHARS else "<too long>"


def declaration(identity: ChannelSessionIdentity, arguments: Mapping[str, object], *, call_id: str | None,
                started_at: datetime | None = None) -> ChannelDeclaration:
    """A channel_identity call of this session as recorded, before its outcome is known."""
    project = arguments.get("project_id")
    return ChannelDeclaration(
        session_id=identity.session_id, project_id=identity.project_id, call_id=call_id,
        want_name=wanted(arguments, "name"), want_task=wanted(arguments, "task_id"),
        want_project=wanted(arguments, "project_id") if isinstance(project, str) else "",
        state=ChannelDeclarationState.PENDING, started_at=started_at,
    )


@dataclass(frozen=True)
class NamesTouched:
    """Who a declaration that set a name or a task may have taken a name from.

    ``session_ids``: the declaring session (it may have dropped its former name or
    task). ``names``: the name it declared, whoever held it before. Mention notices
    bound to them may no longer reach their session. Judged against the state now,
    so a call that comes again (or a redelivery of it) names the same ones.
    """

    project_id: str
    session_ids: tuple[str, ...]
    names: tuple[str, ...]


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
        if await store.settle(plan) in ("settled", "already"):
            return _touched(plan)
    logger.warning("channel_identity call of session %s kept moving; left unsettled", identity.session_id[:8])
    return None


def _touched(plan: Settlement) -> NamesTouched | None:
    if plan.call.state != ChannelDeclarationState.APPLIED or (plan.name is None and plan.task is None):
        return None
    names = (plan.name.name,) if plan.name is not None and plan.name.name else ()
    return NamesTouched(plan.call.project_id, (plan.call.session_id,), names)


@dataclass(frozen=True)
class _Refusal:
    reason: ChannelClaimRejection
    problem: str
    holder: str = ""


async def _decide(repo: StorageRepository, store: ChannelIdentityStore, identity: ChannelSessionIdentity,
                  call: ChannelDeclaration, at: datetime) -> Settlement:
    """The outcome of one call against the state now; nothing is written here."""
    stale = [field for field, asked, applied in (
        ("name", call.want_name, identity.name_applied_at), ("task", call.want_task, identity.task_applied_at),
    ) if asked is not None and applied is not None and at <= applied]
    call = call.model_copy(update={"superseded": ",".join(stale)})
    set_name = call.want_name is not None and "name" not in stale
    set_task = call.want_task is not None and "task" not in stale
    if stale and not (set_name or set_task):
        return Settlement(call=call.model_copy(update={"state": ChannelDeclarationState.SUPERSEDED, "told_at": at}),
                          at=at)

    def refused(refusal: _Refusal) -> Settlement:
        return Settlement(call=call.model_copy(update={
            "state": ChannelDeclarationState.REJECTED, "reason": refusal.reason, "problem": refusal.problem,
            "holder": refusal.holder}), at=at)

    if call.want_project and call.want_project != identity.project_id:
        return refused(_Refusal(ChannelClaimRejection.PROJECT_MISMATCH, "project_mismatch"))
    name = await _name_change(store, identity, call.want_name) if set_name else None
    if isinstance(name, _Refusal):
        return refused(name)
    task = None
    if set_task:
        found = await resolve_task(repo, identity.project_id, call.want_task) if call.want_task else None
        if call.want_task and not isinstance(found, TaskRef):
            return refused(_Refusal(ChannelClaimRejection.TASK_INVALID, found))
        task = TaskChange(found.id if isinstance(found, TaskRef) else None)
    released = None
    if name is not None and name.kind == "transfer":
        released = ChannelDeclaration(session_id=name.from_session, project_id=identity.project_id,
                                      want_name=name.name, state=ChannelDeclarationState.RELEASED,
                                      holder=identity.base_name, settled_at=at)
    applied = call.model_copy(update={
        "state": ChannelDeclarationState.APPLIED,
        "from_session_id": name.from_session if name is not None and name.from_session else None})
    return Settlement(call=applied, at=at, name=name, task=task, released=released)


async def _name_change(store: ChannelIdentityStore, identity: ChannelSessionIdentity,
                       name: str) -> NameChange | _Refusal:
    """What declaring ``name`` does to the session's declared name, or why it cannot."""
    if name == "":
        return NameChange("clear")
    problem = name_problem(name)
    if problem is not None:
        return _Refusal(ChannelClaimRejection.NAME_INVALID, problem)
    holder = await store.name_holder(identity.project_id, name)
    if holder is None:
        return NameChange("take", name)
    session_id, kind = holder
    if kind != DECLARED:
        return _Refusal(ChannelClaimRejection.NAME_INVALID, "base_name")
    if session_id == identity.session_id:
        return NameChange("keep", name)
    other = await store.get(session_id)
    state = await session_presence.of(store, other) if other is not None else ChannelPresence.ABSENT
    if state == ChannelPresence.PRESENT:
        return _Refusal(ChannelClaimRejection.NAME_HELD, "name_held", other.base_name)
    if state == ChannelPresence.UNKNOWN:
        return _Refusal(ChannelClaimRejection.NAME_UNCONFIRMED, "name_unconfirmed", other.base_name)
    return NameChange("transfer", name, session_id)
