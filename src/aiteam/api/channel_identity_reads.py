"""The two read faces of channel identities: the roster of a project's sessions, and the declaration check.

Both serve the local routes (aiteam.api.routes.channel_identities). The rules they
report on (names, tasks, holders, presence) live in aiteam.api.channel_identity
and aiteam.api.session_presence; nothing here writes.

The check answers only what can be told now. A problem with the request itself
(a malformed or reserved name, a base name, a task that is not there or cannot be
mentioned, a Claude Code caller naming a project it is not in) makes the verdict
"invalid". Anything else is "pending": whether the declaration takes effect is
decided when the hook observes the call, and said at the caller's next prompt.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import PurePosixPath

from aiteam.api import session_presence
from aiteam.api.channel_identity import PROBLEM_TEXT, TaskRef, name_problem, resolve_task
from aiteam.storage.channel_identities import BASE, ChannelIdentityStore
from aiteam.storage.repository import StorageRepository
from aiteam.storage.session_launches import SessionLaunchStore
from aiteam.types import ChannelPresence, ChannelSessionIdentity

PENDING_NOTE = "这只是校验，没有写入。结果在你下一次开口时告诉你。"
INVALID_NOTE = "这次声明不会生效："
HELD_NOTE = "多半不会生效：在场会话 {holder} 正持有这个名字。"
UNCONFIRMED_NOTE = "持有这个名字的会话 {holder} 现在无法确认是否已离场，声明多半不会生效。"
NO_ROW_NOTE = (
    "还没观测到本会话的信道身份；hook 已装且授信时，这次调用的开始与完成事件会先建身份行再生效。"
    "hook 没装或没授信时不会生效。"
)
_GROUP = {ChannelPresence.PRESENT: 0, ChannelPresence.UNKNOWN: 1, ChannelPresence.ABSENT: 2}


def _relative(cwd: str, root: str) -> str:
    cwd_path, root_path = PurePosixPath(cwd.replace("\\", "/")), PurePosixPath(root.replace("\\", "/"))
    try:
        relative = cwd_path.relative_to(root_path)
    except ValueError:
        return cwd
    return "." if str(relative) == "." else str(relative)


async def _task_titles(repo: StorageRepository, task_ids: Iterable[str]) -> dict[str, str]:
    titles = {}
    for task_id in sorted(set(task_ids)):
        task = await repo.get_task(task_id, include_memos=False)
        titles[task_id] = task.title if task is not None else ""
    return titles


async def roster(
    repo: StorageRepository, project_id: str, *, limit: int, caller_session_id: str = "",
) -> dict:
    """The project's sessions with a channel identity: present, then unknown, then absent.

    Within a group the most recently active come first; sessions never seen active last.
    """
    store = ChannelIdentityStore(repo.db_url)
    presence = await session_presence.project(store, project_id)
    candidates = {row.session_id: row for row in [
        *await store.get_many(presence.active_ids(), project_id=project_id),
        *await store.in_project(project_id, created_since=presence.now - session_presence.PRESENCE_WINDOW),
        *await store.in_project(project_id, limit=limit),
    ]}
    states = {sid: presence.state(row) for sid, row in candidates.items()}
    activity = await store.leader_activity(session_ids=candidates)

    def order(row: ChannelSessionIdentity) -> tuple:
        last = activity.get(row.session_id)
        return _GROUP[states[row.session_id]], last is None, -last.timestamp() if last is not None else 0.0

    rows = sorted(candidates.values(), key=order)[:limit]
    project = await repo.get_project(project_id)
    root = project.root_path if project is not None and project.root_path else ""
    titles = await _task_titles(repo, [row.task_id for row in rows if row.task_id])
    launches = await SessionLaunchStore(repo.db_url).for_sessions(row.session_id for row in rows)
    items = [{
        "base_name": row.base_name,
        "declared_name": row.declared_name,
        "task": {"id": row.task_id, "mention": row.task_mention, "title": titles.get(row.task_id, "")}
        if row.task_id else None,
        "harness": row.harness.value,
        "cwd": _relative(row.cwd, root) if root and row.cwd else row.cwd,
        "cc_session_name": presence.cc_session_name(row.session_id),
        "presence": states[row.session_id].value,
        "last_active_at": activity[row.session_id].isoformat() if row.session_id in activity else None,
        "is_you": bool(caller_session_id) and row.session_id == caller_session_id,
    } for row in rows]
    for row, item in zip(rows, items, strict=True):
        launch = launches.get(row.session_id)
        if launch is not None and launch.project_id == project_id:
            item["launch"] = {"id": launch.id, "source": launch.source, "source_name": launch.source_name}
    present = sum(1 for state in states.values() if state == ChannelPresence.PRESENT)
    return {"project_id": project_id, "project_root": root, "present": present, "items": items}


async def check_declaration(
    repo: StorageRepository, project_id: str, *, name: str | None, task: str | None, caller_session_id: str,
    explicit_project: bool = False,
) -> dict:
    """Whether a declaration can take effect as written, and who holds the name now. Writes nothing.

    A Claude Code caller is known by its session header: its own project is the one
    checked unless the call named another explicitly, which the observation refuses.
    A caller with no row that did not name the project itself is answered
    "pending" with nothing checked: the project its tool filled in may be one its
    MCP server cached before the session's own was registered.
    """
    store = ChannelIdentityStore(repo.db_url)
    you = await store.get(caller_session_id) if caller_session_id else None
    result: dict = {"project_id": project_id, "name": None, "task": None, "project": None, "you": None}
    problems: list[str] = []
    notes: list[str] = []
    if you is not None:
        result["you"] = {"base_name": you.base_name, "declared_name": you.declared_name,
                         "task_mention": you.task_mention, "project_id": you.project_id}
        if explicit_project and project_id != you.project_id:
            result["project"] = {"valid": False, "problem": "project_mismatch", "your_project_id": you.project_id}
            problems.append("project_mismatch")
        result["project_id"] = project_id = you.project_id
    if you is None and not explicit_project:
        return {**result, "verdict": "pending", "effect": f"{PENDING_NOTE} {NO_ROW_NOTE}"}
    if name is not None:
        result["name"] = await _check_name(store, project_id, name, you)
        problems += [result["name"]["problem"]] if not result["name"]["valid"] else []
        notes += _holder_notes(result["name"].get("holder"))
    if task is not None:
        result["task"] = await _check_task(repo, project_id, task)
        problems += [result["task"]["problem"]] if not result["task"]["valid"] else []
    result["verdict"] = "invalid" if problems else "pending"
    if problems:
        result["effect"] = INVALID_NOTE + "；".join(PROBLEM_TEXT[problem][0] for problem in problems) + "。"
    else:
        no_row = bool(caller_session_id) and you is None
        result["effect"] = " ".join([PENDING_NOTE, *notes, *([NO_ROW_NOTE] if no_row else [])])
    return result


def _holder_notes(holder: dict | None) -> list[str]:
    if not holder or holder["is_you"]:
        return []
    if holder["presence"] == ChannelPresence.PRESENT:
        return [HELD_NOTE.format(holder=holder["base_name"])]
    if holder["presence"] == ChannelPresence.UNKNOWN:
        return [UNCONFIRMED_NOTE.format(holder=holder["base_name"])]
    return []


async def _check_name(store: ChannelIdentityStore, project_id: str, name: str,
                      you: ChannelSessionIdentity | None) -> dict:
    if name == "":
        return {"valid": True, "action": "clear"}
    problem = name_problem(name)
    if problem is not None:
        return {"valid": False, "problem": problem}
    holder = await store.name_holder(project_id, name)
    if holder is not None and holder[1] == BASE:
        return {"valid": False, "problem": "base_name"}
    if holder is None:
        return {"valid": True, "action": "declare", "holder": None}
    mine = you is not None and holder[0] == you.session_id
    row = await store.get(holder[0])
    state = ChannelPresence.PRESENT if mine or row is None else await session_presence.of(store, row)
    return {"valid": True, "action": "declare", "holder": {
        "base_name": row.base_name if row is not None else "", "presence": state.value, "is_you": mine,
    }}


async def _check_task(repo: StorageRepository, project_id: str, task: str) -> dict:
    if task == "":
        return {"valid": True, "action": "clear"}
    found = await resolve_task(repo, project_id, task)
    if not isinstance(found, TaskRef):
        return {"valid": False, "problem": found}
    return {"valid": True, "action": "declare", "task_id": found.id, "mention": found.mention,
            "title": found.title}
