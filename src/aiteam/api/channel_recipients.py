"""Resolve the single public address of a session before storing a channel message."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from aiteam.api.channel_identity import NAME_PATTERN, TaskRef, project_presence, resolve_task
from aiteam.api.session_presence import Presence
from aiteam.clock import ensure_utc
from aiteam.storage.channel_identities import ChannelIdentityStore
from aiteam.storage.repository import StorageRepository
from aiteam.sync import context as sync_context
from aiteam.types import (
    SHARED_NAMES,
    TASK_MENTION_PREFIX,
    ChannelPresence,
    ChannelSessionIdentity,
    HarnessId,
    mention_target,
)


@dataclass(frozen=True)
class Recipient:
    mention: str
    holder: ChannelSessionIdentity | None = None
    reason: str | None = None

    @property
    def unverified(self) -> bool:
        """Only a sync node can accept a name without a local holder."""
        return self.holder is None and self.reason is None


def resolve_mention(
    mention: str, project_id: str | None, holder: ChannelSessionIdentity | None, *, synced: bool = False,
) -> Recipient:
    """Judge a spelling and its project-local holder, including transfers and old names."""
    if not project_id:
        return Recipient(mention, reason="no_project")
    name = mention_target(mention)
    if name.lower() in SHARED_NAMES:
        return Recipient(mention, reason="shared_name_retired")
    if name.lower().startswith(TASK_MENTION_PREFIX):
        return Recipient(mention, reason="task_not_addressable")
    if name.startswith("window:"):
        return Recipient(mention, reason="window_handle")
    if not NAME_PATTERN.fullmatch(name):
        return Recipient(mention, reason="unknown_name")
    if holder and holder.project_id == project_id:
        if name == holder.name:
            return Recipient(mention, holder)
        if name == holder.base_name or name in holder.old_names:
            return Recipient(mention, holder, "renamed")
    return Recipient(mention, reason=None if synced else "unknown_name")


@dataclass
class SendDecision:
    """All spelling errors are reported together. Offline recipients still receive mail."""

    sender: str
    rejected: list[dict[str, str]] = field(default_factory=list)
    unheld: list[dict[str, str]] = field(default_factory=list)


_PRESENCE = {
    ChannelPresence.PRESENT: "在场",
    ChannelPresence.ABSENT: "不在场",
    ChannelPresence.UNKNOWN: "暂时无法确认是否在场",
}
_ERRORS = {
    "no_project": "没有发出。这条消息带了点名，但定不出它属于哪个项目，名字无法解析。"
                  "在项目目录里发，或传 project_id。",
    "shared_name_retired": "没有发出。{name} 是已停用的共享名。用 channel_who 看在场的会话，"
                           "点它们各自的名字。想让频道里的人都看到，就不带 mentions 发（不会提示任何人）。",
    "window_handle": "没有发出。窗口编号只用于显示，请按花名册里的会话名点名。",
    "unknown_name": "没有发出。本项目没有叫 {name} 的会话。channel_who 列出在场会话的名字。"
                    "对方在别的项目时，传那个项目的 project_id。",
}


async def _task_advice(repo: StorageRepository, store: ChannelIdentityStore, project_id: str,
                       mention: str, presence: Presence) -> str:
    task = await resolve_task(repo, project_id, mention_target(mention).lower())
    if not isinstance(task, TaskRef):
        return "任务不能点名。请用 channel_who(task_id=...) 查询负责会话，给任务留话用 task_memo_add。"
    owners = []
    if task.id in await repo.active_task_titles(project_id, [task.id]):
        owners = await store.by_task_prefix(project_id, task.id)
    choices = "、".join(f"{row.name}（{_PRESENCE[presence.state(row)]}）" for row in owners)
    memo_id = task.id[:8]
    if await resolve_task(repo, project_id, memo_id) == "prefix_shared":
        memo_id = task.id
    memo = f'task_memo_add(task_id="{memo_id}")'
    if choices:
        return (f"没有发出。任务不能点名。负责任务 {memo_id} 的会话有 {choices}。"
                f"把 mentions 改成其中的名字再发。要给任务本身留话，用 {memo}。")
    return f"没有发出。任务不能点名，现在也没有会话在负责这个任务。要留话用 {memo}，接手的会话读任务记录时会看到。"


def _last_seen(at: datetime | None, now: datetime) -> str:
    if at is None:
        return "没有可核实的最后活动时间"
    seconds = max(0, int((ensure_utc(now) - ensure_utc(at)).total_seconds()))
    for unit, label in ((86400, "天"), (3600, "小时"), (60, "分钟")):
        if seconds >= unit:
            return f"最后活动在 {seconds // unit} {label}前"
    return "最后活动在 1 分钟内"


async def check_send(repo: StorageRepository, project_id: str | None, mentions: list[str], sender: str,
                     caller_session_id: str) -> SendDecision:
    """Validate before persistence, even when wake delivery is disabled."""
    store = ChannelIdentityStore(repo.db_url)
    if caller_session_id and sender in ("", "agent"):
        caller = await store.get(caller_session_id)
        if caller and caller.harness == HarnessId.CLAUDE_CODE and caller.project_id == project_id:
            sender = caller.name
    decision = SendDecision(sender)
    if not mentions:
        return decision
    spellings = list(dict.fromkeys(mentions))
    if not project_id:
        decision.rejected = [
            {"mention": mention, "reason": "no_project", "explain": _ERRORS["no_project"]} for mention in spellings
        ]
        return decision

    # The first sight of a verified Codex window can allocate its default name.
    presence = await project_presence(repo, store, project_id)
    holders = await store.by_names(project_id, (mention_target(m) for m in spellings))
    synced = bool(sync_context.node_id())
    recipients = [resolve_mention(m, project_id, holders.get(mention_target(m)), synced=synced) for m in spellings]
    for item in recipients:
        if item.reason is None:
            continue
        if item.reason == "task_not_addressable":
            explain = await _task_advice(repo, store, project_id, item.mention, presence)
        elif item.reason == "renamed" and item.holder:
            name = item.holder.name
            state = _PRESENCE[presence.state(item.holder)]
            explain = (f"没有发出。{mention_target(item.mention)} 是一个会话的旧名，它现在叫 {name}（{state}）。"
                       f'把 mentions 改成 ["{name}"] 再发。')
        else:
            explain = _ERRORS[item.reason].format(name=mention_target(item.mention))
        decision.rejected.append({"mention": item.mention, "reason": item.reason, "explain": explain})
    if not decision.rejected:
        decision.unheld = await _unavailable(store, presence, recipients, project_id)
    return decision


async def _unavailable(store: ChannelIdentityStore, presence: Presence, recipients: list[Recipient],
                       project_id: str) -> list[dict[str, str]]:
    absent = [
        r.holder.session_id for r in recipients if r.holder and presence.state(r.holder) == ChannelPresence.ABSENT
    ]
    activity = await store.leader_activity(session_ids=absent, project_id=project_id) if absent else {}
    unheld = []
    for item in recipients:
        if item.unverified:
            status = "unverified"
            explain = "本机是同步节点，无法确认这个名字是否由其他机器上的会话持有。"
        else:
            assert item.holder is not None
            state = presence.state(item.holder)
            if state == ChannelPresence.PRESENT:
                continue
            if state == ChannelPresence.ABSENT:
                status = "holder_absent"
                seen = _last_seen(activity.get(item.holder.session_id), presence.now)
                explain = f"已存。{item.holder.name} 现在不在场（{seen}），它回来或有人接手这个名字后能读到。"
            else:
                status = "holder_unknown"
                explain = "已存。暂时无法确认收件会话是否在场。"
        unheld.append({"mention": item.mention, "kind": "name", "status": status, "explain": explain})
    return unheld
