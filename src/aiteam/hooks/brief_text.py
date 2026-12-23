#!/usr/bin/env python3
"""The text of a Claude Code session's brief: the head, the task-wall counts, the direction memories.

Two callers deliver a brief: the session-start hook (session_bootstrap), and the service on
the first prompt after a start that could not (aiteam.api.turns.brief). Everything the text
needs is handed in (``clean``: hook_core's cleaner for quoted text), so nothing here reads
the process it runs in. What of the brief a context is still owed is user_notice's ``decide``.

Standard library only: hooks load this file by path.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import NamedTuple

# Upper bound for one quoted field (a name, a title, a label) after cleaning, so
# one oversized row cannot flood every injection it appears in.
_QUOTE_CHARS = 200

# The task-wall counts are rendered by the API (three lines, every field cleaned
# there); they are cleaned again line by line and stop at this fuse, so a wrong or
# hostile server cannot flood the brief either.
_DIGEST_FUSE = 1600
_DIGEST_UNAVAILABLE = "任务墙摘要取不到，用 task_list_project 查看"

# The brief's direction-memory section; hook_core renders it for every injection.
MEMORY_HEADER = "=== 方向记忆（团队共享·所有派出 agent 继承） ==="

# The brief's first two lines: what every session does with OS, whatever its role
# (the Leader rules that hold for any session; the ones about dispatching come
# with the first dispatch, workflow_reminder.py).
_PROTOCOL = (
    "协议：有可交接进展用 task_memo_add 回写任务；研究、设计、分析产出用 report_save 留存；"
    "同一方法失败 3 次换思路或上报；战术自己定，项目方向与重大架构请示用户。"
)
_ON_DEMAND = "任务墙与团队按需查：task_list_project（开头是全墙摘要）、/os-status；工具面见 /os-help。"
# An API from before counts_text sends the whole digest; its first three lines are
# the counts, under a header that announces rows the brief does not carry.
_OPEN_TOTAL_RE = re.compile(r"未关 (\d+) 条")


class Place(NamedTuple):
    """Where a session runs: its project ("" for a directory that is not one) and the registration prompt state."""

    cwd: str
    project_id: str
    project_name: str
    dismissed: bool


def digest_lines(clean, text: object) -> list[str]:
    """The digest block, line by line: each line cleaned, its indent kept, the total fused.

    Server lines use single spaces and a two-space indent, so a clean line comes
    out byte for byte. Nothing usable (unreachable, timeout, an API without the
    endpoint, a body without text) becomes the one fallback line.
    """
    lines = []
    used = 0
    for raw in (text if isinstance(text, str) else "").split("\n"):
        body = clean(raw)[:_QUOTE_CHARS]
        if not body:
            continue
        line = " " * min(len(raw) - len(raw.lstrip(" ")), 4) + body
        if used + len(line) > _DIGEST_FUSE:
            break
        lines.append(line)
        used += len(line) + 1
    return lines or [_DIGEST_UNAVAILABLE]


def _counts_header(open_total: str) -> str:
    """The counts block header (aiteam.loop.task_wall_engine.render_digest_counts says the same)."""
    return f"=== 任务墙：未关 {open_total} 条（明细、最近动静与最优先 5 条用 task_list_project） ==="


def _task_wall_lines(clean, digest: object) -> list[str]:
    """The task-wall counts the API rendered (``counts_text``), cleaned line by line, then a blank line.

    An API from before the counts sends only the whole digest: its two count
    lines, under the counts header.
    """
    text = digest.get("counts_text") if isinstance(digest, dict) else None
    if not isinstance(text, str) and isinstance(digest, dict) and isinstance(digest.get("text"), str):
        head, *rest = digest["text"].split("\n")
        found = _OPEN_TOTAL_RE.search(head)
        text = "\n".join([_counts_header(found.group(1)) if found else head, *rest[:2]])
    return digest_lines(clean, text) + [""]


def _protocol_lines(clean, project_name: str, cli_hint: str) -> list[str]:
    name = clean(project_name)[:_QUOTE_CHARS]
    first = f"[AI Team OS] 项目「{name}」。{_PROTOCOL}" if name else f"[AI Team OS] {_PROTOCOL}"
    return [first, _ON_DEMAND, *([cli_hint] if cli_hint else []), ""]


def _unregistered_brief(place: Place, memory_lines: list, cli_hint: str) -> str:
    """未注册目录的极简简报（2026-07-21 串线事故根治）。

    只输出：① 身份说明 + 注册/忽略引导 + 必要的桌面命令路径；② 合法全局纪律（global/user 桶）+ 本目录
    指纹临时桶记忆（``memory_lines``，API 按目录推导，绝不含其他项目的
    project 记忆）。**刻意不输出** 协议与任务墙：那些是注册项目工作台内容，对无关
    目录是噪音（事故实录：未注册目录的会话被灌入其他项目的框架文字）。"""
    lines = ["[AI Team OS] 当前目录未注册为 OS 项目 — 极简简报", ""]
    if not place.dismissed:
        cwd = place.cwd
        dir_name = Path(cwd).name or cwd
        lines += [
            "⚠️ 当前目录未注册到 AI Team OS 项目系统：",
            f"   {cwd}",
            "",
            "注册后可用任务墙/会议/报告/Dashboard 与项目隔离；不注册则本会话",
            "仅继承全局纪律 + 本目录的临时记忆，不参与任何团队工作台。",
            "",
            f"→ 用户说\"注册\"/\"是\"/\"好\" → 执行: project_create(name='{dir_name}', root_path='{cwd}')",
            f"→ 用户说\"不用\"/\"不注册\"/\"不要\" → 执行: dismiss_project_registration(cwd='{cwd}')",
            "",
        ]
    if cli_hint:
        lines += [cli_hint, ""]
    return "\n".join([*lines, *memory_lines])


def whole(clean, place: Place, memory_lines: list, digest: object, cli_hint: str = "") -> str:
    """The brief of a context that holds none of it yet: the same for every session of a project."""
    if not place.project_id:
        return _unregistered_brief(place, memory_lines, cli_hint)
    return "\n".join([*_protocol_lines(clean, place.project_name, cli_hint), *_task_wall_lines(clean, digest),
                      *memory_lines])
