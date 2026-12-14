"""The two read faces of channel identities: the roster of a project's sessions, and the declaration check.

Both serve the local routes (aiteam.api.routes.channel_identities). The rules they
report on (names, tasks, holders, presence) live in aiteam.api.channel_identity
and aiteam.api.session_presence. A roster lookup can observe a new Codex
window and reserve its base name before that window's first hook.

The check reports malformed names, invalid tasks and project mismatches as
"invalid". Valid requests are "pending" until the hook settles them, and the
caller gets the outcome on its next prompt.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import PurePosixPath

from aiteam.api import codex_views, session_presence
from aiteam.api.channel_identity import PROBLEM_TEXT, name_problem, project_presence, task_change_for
from aiteam.api.codex_windows import CodexWindow, WindowSnapshot, WindowTarget
from aiteam.api.wake_push.specs import delivery_sources
from aiteam.storage.channel_identities import BASE, OLD, ChannelIdentityStore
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


def _is_caller(row: ChannelSessionIdentity, caller_session_id: str) -> bool:
    return row.harness == HarnessId.CLAUDE_CODE and row.session_id == caller_session_id


def _identity_item(row: ChannelSessionIdentity, titles: dict[str, str], state: ChannelPresence,
                   caller_session_id: str) -> dict:
    return {
        "name": row.name,
        "tasks": [{"id": task_id, "title": titles[task_id]} for task_id in row.task_ids if task_id in titles],
        "harness": row.harness.value, "presence": state.value,
        "is_you": _is_caller(row, caller_session_id),
    }


async def _add_identity_details(items: list[dict], rows: list[ChannelSessionIdentity],
                                presence: session_presence.Presence, *, root: str, activity: dict[str, datetime],
                                launches: SessionLaunchStore) -> None:
    by_session = await launches.for_sessions(row.session_id for row in rows)
    for row, item in zip(rows, items, strict=True):
        sid = row.session_id
        last = activity.get(sid)
        item.update(base_name=row.base_name, cwd=_relative(row.cwd, root) if root and row.cwd else row.cwd,
                    cc_session_name=presence.cc_session_name(sid),
                    last_active_at=last.isoformat() if last else None)
        launch = by_session.get(sid)
        if launch is not None and launch.project_id == row.project_id:
            item["launch"] = {"id": launch.id, "source": launch.source, "source_name": launch.source_name}


async def _roster_rows(
    store: ChannelIdentityStore, project_id: str, presence: session_presence.Presence,
    *, limit: int, include_history: bool, caller_session_id: str,
    task_matches: list[ChannelSessionIdentity] | None,
) -> tuple[list[ChannelSessionIdentity], dict[str, ChannelPresence], dict[str, datetime]]:
    active_ids = presence.active_ids()
    if caller_session_id:
        active_ids.add(caller_session_id)
    observed = await store.get_many(active_ids, project_id=project_id)
    caller = next((row for row in observed if _is_caller(row, caller_session_id)), None)
    states = {row.session_id: presence.state(row) for row in observed}
    if task_matches is not None:
        candidates = task_matches
    elif include_history:
        recent = await store.in_project(project_id, created_since=presence.now - session_presence.PRESENCE_WINDOW)
        newest = await store.in_project(project_id, limit=limit)
        candidates = [*observed, *recent, *newest]
    else:
        candidates = [row for row in observed if states[row.session_id] == ChannelPresence.PRESENT]
    by_session = {row.session_id: row for row in candidates}
    if caller is not None:
        by_session[caller.session_id] = caller
    rows = list(by_session.values())
    states.update((row.session_id, presence.state(row)) for row in rows if row.session_id not in states)
    activity = await store.leader_activity(session_ids=(row.session_id for row in rows)) if rows else {}

    def order(row: ChannelSessionIdentity) -> tuple:
        last = activity.get(row.session_id)
        return _GROUP[states[row.session_id]], last is None, -last.timestamp() if last is not None else 0.0

    visible = sorted(rows, key=order)[:limit]
    if caller is not None and all(row.session_id != caller_session_id for row in visible):
        visible[-1] = caller
    return visible, states, activity


async def roster(
    repo: StorageRepository, project_id: str, *, limit: int, caller_session_id: str = "",
    include_history: bool = False, include_unknown_windows: bool = False, task_id: str | None = None,
) -> tuple[dict, session_presence.Presence]:
    """List sessions and return the same presence snapshot for any receipt lookup."""
    store = ChannelIdentityStore(repo.db_url)
    presence = await project_presence(repo, store, project_id)
    task_matches = None
    if task_id is not None:
        active_tasks = await repo.active_task_titles(project_id, (task_id,))
        task_matches = await store.by_task_prefix(project_id, task_id) if task_id in active_tasks else []
    rows, states, activity = await _roster_rows(
        store, project_id, presence, limit=limit, include_history=include_history,
        caller_session_id=caller_session_id, task_matches=task_matches,
    )
    present_ids = {sid for sid, state in states.items() if state == ChannelPresence.PRESENT}
    history_count = await store.count_in_project(project_id) - len(present_ids)
    titles = await repo.active_task_titles(project_id, {task_id for row in rows for task_id in row.task_ids})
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
    repo: StorageRepository, project_id: str, *, name: str | None, caller_session_id: str,
    task_id: str | None = None, add_tasks: list[str] | None = None, drop_tasks: list[str] | None = None,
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
        result["you"] = {"name": you.name, "task_ids": list(you.task_ids), "project_id": you.project_id}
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
    task_check = await _check_tasks(
        repo, project_id, identity=you, task_id=task_id, add_tasks=add_tasks, drop_tasks=drop_tasks,
    )
    if task_check is not None:
        result["task"] = task_check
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
        return [HELD_NOTE.format(holder=holder["name"])]
    if holder["presence"] == ChannelPresence.UNKNOWN:
        return [UNCONFIRMED_NOTE.format(holder=holder["name"])]
    return []


async def _check_name(store: ChannelIdentityStore, project_id: str, name: str,
                      you: ChannelSessionIdentity | None) -> dict:
    if name == "" or (you is not None and name == you.base_name):
        return {"valid": True, "action": "clear"}
    problem = name_problem(name)
    if problem is not None:
        return {"valid": False, "problem": problem}
    holder = await store.name_record(project_id, name)
    if holder is None or holder.kind == OLD:
        return {"valid": True, "action": "declare", "holder": None}
    if holder.kind == BASE:
        return {"valid": False, "problem": "base_name"}
    row = await store.get(holder.session_id)
    if row is None:
        return {"valid": True, "action": "declare", "holder": None}
    mine = you is not None and row.session_id == you.session_id
    state = ChannelPresence.PRESENT if mine else await session_presence.of(store, row)
    return {"valid": True, "action": "declare", "holder": {
        "name": row.name, "presence": state.value, "is_you": mine,
    }}


async def _check_tasks(
    repo: StorageRepository, project_id: str, *, identity: ChannelSessionIdentity | None,
    task_id: str | None, add_tasks: list[str] | None, drop_tasks: list[str] | None,
) -> dict | None:
    change = await task_change_for(
        repo, project_id, identity=identity, task_id=task_id, add_tasks=add_tasks, drop_tasks=drop_tasks,
    )
    if change is None:
        return None
    if isinstance(change, str):
        return {"valid": False, "problem": change}
    result = {"valid": True, "add": list(change.add), "drop": list(change.drop), "clear": change.clear}
    if task_id is not None and not (add_tasks or drop_tasks):
        if change.clear:
            result["action"] = "clear"
        else:
            result.update(action="declare", task_id=change.add[0])
    return result
