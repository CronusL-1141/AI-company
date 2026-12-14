"""The two read faces of channel identities: the roster of a project's sessions, and the declaration check.

Both serve the local routes (aiteam.api.routes.channel_identities). The rules they
report on (names, tasks, holders, presence) live in aiteam.api.channel_identity
and aiteam.api.session_presence. A roster lookup can observe a new Codex
window and reserve its base name before that window's first hook.

The check answers only what can be told now. A problem with the request itself
(a malformed or reserved name, a base name, a task that is not there or cannot be
mentioned, a Claude Code caller naming a project it is not in) makes the verdict
"invalid". Anything else is "pending": whether the declaration takes effect is
decided when the hook observes the call, and said at the caller's next prompt.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from pathlib import PurePosixPath

from aiteam.api import codex_views, session_presence
from aiteam.api.channel_identity import PROBLEM_TEXT, TaskRef, name_problem, project_presence, resolve_task
from aiteam.api.codex_windows import CodexWindow, WindowSnapshot, WindowTarget
from aiteam.api.wake_push.specs import delivery_sources
from aiteam.storage.channel_identities import BASE, ChannelIdentityStore
from aiteam.storage.repository import StorageRepository
from aiteam.storage.session_launches import SessionLaunchStore
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import ChannelPresence, ChannelSessionIdentity, HarnessId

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


def _window_item(view: CodexWindow, opened: set[str], *, writer: WindowTarget | None = None) -> dict:
    home = view.codex_home
    reason = view.reason or None
    if writer is not None:
        home = writer.codex_home or home
    else:
        reason = "codex_window_unknown" if view.thread_id else reason or "thread_unknown"
    return {
        "window_id": codex_views.public_id(view),
        "thread_id": view.thread_id if writer is not None else None, "tab_thread_id": view.tab_thread_id,
        "source": "os" if view.launch_id in opened else view.launch_source,
        "interface": view.launch_source, "mode": view.mode, "active": view.active,
        "cwd": str(view.cwd) if view.cwd else None, "cwd_kind": view.cwd_kind,
        "codex_home": str(home) if home else None, "reason": reason,
    }


def _split_windows(
    windows: WindowSnapshot, present_ids: set[str],
) -> tuple[dict[str, CodexWindow], list[CodexWindow], int]:
    """Pair confirmed windows with their current identity, counting all other visible interfaces."""
    confirmed: dict[str, CodexWindow] = {}
    unknown = []
    panels = 0
    for view in windows.windows:
        if view.reason == "vscode_unclassified_panel":
            # The same Webview type is used by diffs and settings.
            panels += 1
        elif view.thread_id is not None and view.thread_id in present_ids:
            confirmed[view.thread_id] = view
        else:
            unknown.append(view)
    return confirmed, unknown, panels


def _window_summary(windows: WindowSnapshot, *, total: int, unknown: list[CodexWindow], panels: int,
                    opened: set[str], limit: int, include_unknown: bool) -> dict:
    summary: dict = {"total": total, "unknown_threads": len(unknown), "native_scan_complete": windows.complete,
               "unclassified_panels": panels}
    notes = []
    if unknown:
        notes.append("无法确认当前线程的窗口不可点名。")
    if not windows.complete:
        notes.append("本次扫描不完整，窗口计数可能偏低。")
    if notes:
        summary["note"] = "".join(notes)
    if include_unknown:
        views = sorted(unknown, key=codex_views.public_id)[:limit]
        summary.update(
            truncated=len(unknown) > limit, diagnostics=list(windows.diagnostics),
            items=[_window_item(view, opened) for view in views],
        )
    return summary


def _identity_item(row: ChannelSessionIdentity, titles: dict[str, str], state: ChannelPresence,
                   caller_session_id: str) -> dict:
    return {
        "base_name": row.base_name, "declared_name": row.declared_name,
        "task": {"id": row.task_id, "mention": row.task_mention, "title": titles.get(row.task_id, "")}
        if row.task_id else None,
        "harness": row.harness.value, "presence": state.value,
        "is_you": row.harness == HarnessId.CLAUDE_CODE and row.session_id == caller_session_id,
    }


async def _add_identity_details(items: list[dict], rows: list[ChannelSessionIdentity],
                                presence: session_presence.Presence, *, root: str, activity: dict[str, datetime],
                                launches: SessionLaunchStore) -> None:
    by_session = await launches.for_sessions(row.session_id for row in rows)
    for row, item in zip(rows, items, strict=True):
        sid = row.session_id
        last = activity.get(sid)
        item.update(cwd=_relative(row.cwd, root) if root and row.cwd else row.cwd,
                    cc_session_name=presence.cc_session_name(sid),
                    last_active_at=last.isoformat() if last else None)
        launch = by_session.get(sid)
        if launch is not None and launch.project_id == row.project_id:
            item["launch"] = {"id": launch.id, "source": launch.source, "source_name": launch.source_name}


async def _roster_rows(
    store: ChannelIdentityStore, project_id: str, presence: session_presence.Presence,
    *, limit: int, include_history: bool,
) -> tuple[list[ChannelSessionIdentity], dict[str, ChannelPresence], dict[str, datetime]]:
    candidates = await store.get_many(presence.active_ids(), project_id=project_id)
    if include_history:
        candidates += await store.in_project(project_id, created_since=presence.now - session_presence.PRESENCE_WINDOW)
        candidates += await store.in_project(project_id, limit=limit)
    by_session = {row.session_id: row for row in candidates}
    states = {sid: presence.state(row) for sid, row in by_session.items()}
    rows = [row for sid, row in by_session.items() if include_history or states[sid] == ChannelPresence.PRESENT]
    activity = await store.leader_activity(session_ids=(row.session_id for row in rows)) if rows else {}

    def order(row: ChannelSessionIdentity) -> tuple:
        last = activity.get(row.session_id)
        return _GROUP[states[row.session_id]], last is None, -last.timestamp() if last is not None else 0.0

    return sorted(rows, key=order)[:limit], states, activity


async def roster(
    repo: StorageRepository, project_id: str, *, limit: int, caller_session_id: str = "",
    include_history: bool = False, include_unknown_windows: bool = False,
) -> tuple[dict, session_presence.Presence]:
    """List sessions and return the same presence snapshot for any receipt lookup."""
    store = ChannelIdentityStore(repo.db_url)
    presence = await project_presence(repo, store, project_id)
    rows, states, activity = await _roster_rows(
        store, project_id, presence, limit=limit, include_history=include_history,
    )
    present_ids = {sid for sid, state in states.items() if state == ChannelPresence.PRESENT}
    history_count = await store.count_in_project(project_id) - len(present_ids)
    titles = await _task_titles(repo, [row.task_id for row in rows if row.task_id])
    launches = SessionLaunchStore(repo.db_url)
    items = [_identity_item(row, titles, states[row.session_id], caller_session_id) for row in rows]
    data = {"project_id": project_id, "present": len(present_ids), "history_count": history_count, "items": items}
    if include_history:
        project = await repo.get_project(project_id)
        root = (project.root_path or "") if project is not None else ""
        data["project_root"] = root
        await _add_identity_details(items, rows, presence, root=root, activity=activity, launches=launches)

    windows = presence.windows
    confirmed, unknown, panels = _split_windows(windows, present_ids)
    visible = [confirmed[row.session_id] for row in rows if row.session_id in confirmed]
    launch_views = visible + unknown if include_unknown_windows else visible
    opened = await launches.codex_launches(project_id, (v.launch_id for v in launch_views if v.launch_id))
    backlogs = await WakePushStore(repo.db_url).codex_recipient_backlogs(
        project_id, delivery_sources(), [row.session_id for row in rows if row.harness == HarnessId.CODEX],
        now=presence.now, live_threads=presence.possible_codex_threads(), open_windows=presence.open_window_ids,
    )
    for row, item in zip(rows, items, strict=True):
        count, oldest = backlogs.get(row.session_id, (0, None))
        item["pending_wakes"] = count
        item["oldest_pending_seconds"] = max(0, int((presence.now - oldest).total_seconds())) if oldest else 0
        if view := confirmed.get(row.session_id):
            writer, = windows.targets[row.session_id]
            item["codex_window"] = _window_item(view, opened, writer=writer)
    data["codex_windows"] = _window_summary(
        windows, total=len(confirmed) + len(unknown), unknown=unknown, panels=panels,
        opened=opened, limit=limit, include_unknown=include_unknown_windows,
    )
    return data, presence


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
