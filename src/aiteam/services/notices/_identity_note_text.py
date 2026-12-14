"""Language and formatting for the model's channel identity note."""

from __future__ import annotations

from collections.abc import Sequence

from aiteam.api.channel_identity import PROBLEM_TEXT, shown
from aiteam.text_safety import clean_text
from aiteam.types import (
    MAX_CHANNEL_TASKS,
    ChannelDeclaration,
    ChannelDeclarationDetails,
    ChannelDeclarationState,
    ChannelSessionIdentity,
)

_TEXT = {
    "zh": {
        "intro": "你在 OS 信道上的名字：{name}。负责的任务：{tasks}。",
        "default": "（系统默认名，可以用 channel_identity(name=…) 改）",
        "no_tasks": "无",
        "task_title": "{id}（{title}）",
        "usage": "别的会话点这个名字找你。改名、增减任务用 channel_identity，查别的会话用 channel_who。",
        "outcomes": "声明结果：",
        "older": "另有 {n} 条更早的结果略去。",
        "renamed": "已改名为 {name}。旧名 {previous} 不再能点名，点它的会话会被告知新名字；"
                   "旧名下没读的消息仍在你的未读里。",
        "takeover": "已接手名字 {name}{source}，{unread}。",
        "takeover_old": "（原持有者已改用其他名字）",
        "takeover_absent": "（原持有者已离场）",
        "unread_count": "它名下 {count} 条没读的消息转到了你的未读里",
        "unread_unknown": "它名下没读的消息已转到你的未读里",
        "released": "你原来的名字 {name} 在你离场期间由另一个会话接手，名下没读的消息已转给它。"
                    "你现在的名字是 {current}。",
        "added": "已加上任务 {items}",
        "dropped": "已撤掉任务 {items}",
        "same_tasks": "任务关联没有变化",
        "task_count": "{changes}，现在负责 {count} 个任务。",
        "applied": "声明已生效（{what}）。",
        "applied_nothing": "这次调用没有改动名字或任务。",
        "rejected": "{what} 没有生效：{why}。",
        "unknown_reason": "未记录原因",
        "superseded": "{what} 没有生效：另一次更新的声明已经改过它。",
        "call": "这次声明", "name": "名字 {value}", "clear_name": "清除名字",
        "add": "追加任务 {items}", "drop": "撤掉任务 {items}", "clear_tasks": "撤掉全部任务",
    },
    "en": {
        "intro": "Your name on the OS channels: {name}. Tasks you handle: {tasks}.",
        "default": " (system default, change it with channel_identity(name=…))",
        "no_tasks": "none",
        "task_title": "{id} ({title})",
        "usage": "Other sessions can mention this name to reach you. Use channel_identity to rename yourself or "
                 "add or drop tasks, and channel_who to find other sessions.",
        "outcomes": "Declaration outcomes:",
        "older": "{n} older outcome(s) left out.",
        "renamed": "Renamed to {name}. Your old name {previous} no longer accepts mentions. "
                   "Senders who mention it will be shown your current name. "
                   "Unread messages for the old name are still in your inbox.",
        "takeover": "Took over the name {name}{source}. {unread}.",
        "takeover_old": " (the former holder switched to another name)",
        "takeover_absent": " (the former holder was away)",
        "unread_count": "{count} unread {messages} for that name moved to your inbox",
        "unread_unknown": "Unread messages for that name moved to your inbox",
        "released": "Another session took over your former name {name} while you were away. "
                    "Its unread messages went to that session. Your current name is {current}.",
        "added": "Added tasks {items}",
        "dropped": "Dropped tasks {items}",
        "same_tasks": "Your task links stayed the same",
        "task_count": "{changes}. Tasks you now handle: {count}.",
        "applied": "Declaration took effect ({what}).",
        "applied_nothing": "This call changed neither the name nor the tasks.",
        "rejected": "{what} did not take effect: {why}.",
        "unknown_reason": "no reason was recorded",
        "superseded": "{what} did not take effect: a newer declaration had already changed it.",
        "call": "This declaration", "name": "name {value}", "clear_name": "clearing the name",
        "add": "adding tasks {items}", "drop": "dropping tasks {items}", "clear_tasks": "dropping every task",
    },
}


def render(
    identity: ChannelSessionIdentity,
    outcomes: list[ChannelDeclaration],
    *,
    names_due: bool,
    titles: dict[str, str],
    older: int,
    language: str,
) -> str:
    lang = language if language in _TEXT else "en"
    text = _TEXT[lang]
    lines = [_intro(identity, titles, lang), text["usage"]] if names_due else []
    if outcomes:
        lines.append(text["outcomes"])
        if older:
            lines.append(text["older"].format(n=older))
        lines.extend(f"- {_outcome(call, identity.name, titles, lang)}" for call in outcomes)
    return "\n".join(lines)


def _intro(identity: ChannelSessionIdentity, titles: dict[str, str], lang: str) -> str:
    text = _TEXT[lang]
    name = f"`{identity.name}`"
    if identity.name == identity.base_name:
        name += text["default"]
    tasks = _task_list([task_id for task_id in identity.task_ids if task_id in titles], titles, lang)
    return text["intro"].format(name=name, tasks=tasks or text["no_tasks"])


def _token(value: str | None, lang: str) -> str:
    label = shown(value, lang)
    return f"`{label}`" if label == value else label


def _join(items: list[str], lang: str) -> str:
    return ("、" if lang == "zh" else ", ").join(items)


def _task_list(task_ids: Sequence[str], titles: dict[str, str], lang: str) -> str:
    items = []
    for task_id in task_ids:
        identifier = _token(task_id, lang)
        title = clean_text(titles.get(task_id))[:120]
        items.append(_TEXT[lang]["task_title"].format(id=identifier, title=title) if title else identifier)
    return _join(items, lang)


def _requested_tasks(task_ids: Sequence[str], lang: str) -> str:
    tokens = _task_list(task_ids[:MAX_CHANNEL_TASKS], {}, lang)
    return tokens + "…" if len(task_ids) > MAX_CHANNEL_TASKS else tokens


def _requested(call: ChannelDeclaration, lang: str, fields: set[str]) -> str:
    text, items = _TEXT[lang], []
    if "name" in fields and call.want_name is not None:
        items.append(text["name"].format(value=_token(call.want_name, lang)) if call.want_name else text["clear_name"])
    if "task" in fields:
        add = list(call.add_tasks or ())
        if call.want_task:
            add.append(call.want_task.removeprefix("task-"))
        if add:
            items.append(text["add"].format(items=_requested_tasks(add, lang)))
        if call.drop_tasks:
            items.append(text["drop"].format(items=_requested_tasks(call.drop_tasks, lang)))
        if call.want_task == "":
            items.append(text["clear_tasks"])
    return _join(items, lang)


def _outcome(call: ChannelDeclaration, current_name: str, titles: dict[str, str], lang: str) -> str:
    text = _TEXT[lang]
    stale = set(call.superseded.split(",")) - {""}
    if call.state == ChannelDeclarationState.RELEASED:
        return text["released"].format(name=_token(call.want_name, lang), current=f"`{current_name}`")
    if call.state == ChannelDeclarationState.REJECTED:
        reason, reason_en = PROBLEM_TEXT.get(call.problem, (text["unknown_reason"],) * 2)
        wanted = _requested(call, lang, {"name", "task"}) or text["call"]
        why = (reason if lang == "zh" else reason_en).format(holder=call.holder)
        return text["rejected"].format(what=wanted, why=why)

    lines = _applied(call, titles, lang, stale)
    if stale:
        wanted = _requested(call, lang, stale) or text["call"]
        lines.append(text["superseded"].format(what=wanted))
    return " ".join(lines)


def _applied(
    call: ChannelDeclaration, titles: dict[str, str], lang: str, stale: set[str]
) -> list[str]:
    text = _TEXT[lang]
    details = call.details
    if details is None and not call.from_session_id:
        wanted = _requested(call, lang, {"name", "task"} - stale)
        return [text["applied"].format(what=wanted) if wanted else text["applied_nothing"]]

    lines = []
    if call.from_session_id:
        lines.append(_takeover(call, lang))
    elif details and details.new_name and details.previous_name and details.new_name != details.previous_name:
        lines.append(text["renamed"].format(name=_token(details.new_name, lang),
                                            previous=_token(details.previous_name, lang)))
    if details and details.task_count is not None:
        lines.append(_task_changes(details, titles, lang))
    return lines or [text["applied_nothing"]]


def _takeover(call: ChannelDeclaration, lang: str) -> str:
    text = _TEXT[lang]
    details, source = call.details, ""
    unread = text["unread_unknown"]
    if details is not None:
        source = text["takeover_old"] if details.takeover_from_old_name else text["takeover_absent"]
        count = details.takeover_unread
        if count is not None:
            unread = text["unread_count"].format(count=count, messages="message" if count == 1 else "messages")
    return text["takeover"].format(name=_token(call.want_name, lang), source=source, unread=unread)


def _task_changes(details: ChannelDeclarationDetails, titles: dict[str, str], lang: str) -> str:
    text = _TEXT[lang]
    changes = [
        text[action].format(items=_task_list(task_ids, titles, lang))
        for action, task_ids in (("added", details.added_task_ids), ("dropped", details.dropped_task_ids))
        if task_ids
    ]
    return text["task_count"].format(changes=_join(changes, lang) or text["same_tasks"], count=details.task_count)
