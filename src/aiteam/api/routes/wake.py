"""AI Team OS — Wake actionable route.

唤醒体系 v2（docs/wake-loop-v2-design.md §7.1）的单一只读判据端点。
事件 watcher（scripts/os-watch.sh）轮询它、turn-end guard（hooks/turn_end_guard.py）
停机时查它，共用同一判据。判据逻辑集中在 wake_actionable.py（可单测），本文件仅做薄
HTTP 包装。

用 get_repository（不带项目 scope）：判据模块内部按 team_id/session_id/project_id 显式
过滤，避免 ambient _project_scope 造成的双重过滤。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from aiteam.api import wake_actionable
from aiteam.api.cc_config_scope import SESSION_HEADER
from aiteam.api.deps import get_repository
from aiteam.storage.repository import StorageRepository
from aiteam.types import RouteSurface

router = APIRouter(tags=["wake"])
# Sync face of these routes (aiteam.sync.surface): Whether this machine's leader session has something to wake for.
ROUTE_SURFACE = RouteSurface.session()


@router.get("/api/wake/actionable")
async def get_wake_actionable(
    request: Request,
    session_id: str = "",
    team_id: str = "",
    project_id: str = "",
    since: str = "",
    reader: str = "",
    signals: str = "",
    repo: StorageRepository = Depends(get_repository),
) -> dict:
    """判断 Leader 会话当前是否有"值得被唤醒处理"的事件。

    Query params（全部可选）：
    - session_id: 归属 workflow_runs 的启动会话
    - team_id: 归属 agents 的团队
    - project_id: 归属 task_memos/信道点名/briefings 的项目（缺省依次从 team、本会话
      Leader 行解析；仍解析不出时响应的 warning 说明哪些信号无从统计，deaf=true 表示
      所请求的信号全都依赖项目、这次请求永远不会 actionable）
    - since: ISO8601 时间水位（带偏移或不带均可；不带偏移按 UTC 读），只统计其后的增量事件
    - reader: 自己的会话名。当前名、旧名和默认名均指向同一收件箱，没人持有的名字仅查该名。
      带有 X-CC-Session-Id 会话头时可省略 reader，按该会话在本项目的收件箱统计。
    - signals: 逗号分隔，取值 agents/runs/memos/mentions，缺省全要。只决定哪几类
      参与 actionable 判定，**计数永远全部返回**。用于"我现在只等对端回话"这类
      场景：共用一个项目时，对端子 agent 的每条进展 memo 都会把本会话唤醒，而
      watcher 一退出就卸岗。无法解析时退回全集（见 parse_signals 的降级取向）。

    返回见 wake_actionable.compute_actionable。绝不 500：内部任何失败降级为保守值。
    """
    return await wake_actionable.compute_actionable(
        repo,
        session_id=session_id,
        team_id=team_id,
        project_id=project_id,
        since_raw=since or None,
        reader=reader,
        signals_raw=signals or None,
        reader_session_id=request.headers.get(SESSION_HEADER, ""),
    )
