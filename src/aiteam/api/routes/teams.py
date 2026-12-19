"""AI Team OS — Team management routes."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query

from aiteam.api.deps import get_hook_translator, get_manager, get_repository, get_scoped_repository
from aiteam.api.hook_translator import HookTranslator
from aiteam.api.schemas import (
    APIListResponse,
    APIResponse,
    TeamUpdate,
)
from aiteam.clock import utc_now
from aiteam.loop.failure_alchemy import FailureAlchemist
from aiteam.orchestrator.team_manager import TeamManager
from aiteam.services.execution_lanes import add_member_work
from aiteam.storage.dashboard_teams import (
    TeamFilter,
    dashboard_summary,
    dashboard_totals,
    live_agents,
    team_names,
)
from aiteam.storage.repository import StorageRepository
from aiteam.sync.surface import route_surface
from aiteam.types import (
    AgentStatus,
    DashboardTeamSummary,
    DashboardTotals,
    LiveAgentTeam,
    RouteSurface,
    TaskStatus,
    Team,
    TeamName,
    TeamStatus,
    TeamStatusSummary,
)

router = APIRouter(prefix="/api/teams", tags=["teams"])
# Sync face of these routes (aiteam.sync.surface): Teams belong to the node their session runs on.
ROUTE_SURFACE = RouteSurface.session()

TeamOrigin = Annotated[
    str | None, Query(max_length=64, description="Only teams of this node; empty: not recorded"),
]
TeamProject = Annotated[str, Query(description="Only teams of this project; empty: every project")]
RecentMembers = Annotated[
    int | None,
    Query(ge=0, le=100, description="Per team: the working members and this many of the latest others; absent: all"),
]


class DashboardSummaryResponse(APIResponse[list[DashboardTeamSummary]]):
    """The listed teams, plus the counts over every visible one."""

    totals: DashboardTotals


def _resolve_cc_pids(teams: list[Team]) -> list[Team]:
    """Fill in ``cc_pid`` on session container teams so the UI can group them.

    A CC session owns exactly one container team, and CC never rewrites a team
    directory's ``leadSessionId`` — so one long-running process accumulates several
    container teams (old ones completed, the current one active) that a user reads
    as a single window. Grouping them is a display concern only; ownership stays
    exactly where it is (2026-07-27 ruling).

    Two ways to know which process owns a container, both exact:
      1. ``config.cc_pid``, stamped at creation from the registry;
      2. the registry right now, when the container's session is still some
         process's current session — this covers containers born before (1).
    Anything else stays None. Historical sessions are genuinely unknowable from a
    single registry snapshot (the file is rewritten in place on every session
    change), and cwd/start-time matching was ruled out as ambiguous, so an
    unresolved container simply stands on its own.
    """
    from aiteam.api import session_registry

    containers = [
        t for t in teams if (t.config or {}).get("kind") == "session" and t.config.get("cc_pid") is None
    ]
    live: dict[str, int] = {}
    if containers:
        try:
            live = {r.session_id: r.pid for r in session_registry.read_sessions() if r.session_id}
        except Exception:  # noqa: BLE001 — 注册表读不到就是不知道，列表照常返回
            live = {}
    for team in teams:
        config = team.config or {}
        if config.get("kind") != "session":
            continue
        stamped = config.get("cc_pid")
        if isinstance(stamped, int):
            team.cc_pid = stamped
        else:
            team.cc_pid = live.get(config.get("owner_session_id") or "")
    return teams


@router.get("", response_model=APIListResponse[Team])
async def list_teams(
    origin: TeamOrigin = None,
    project_id: TeamProject = "",
    status: TeamStatus | None = Query(None, description="Only teams of this status"),
    repo: StorageRepository = Depends(get_scoped_repository),
) -> APIListResponse[Team]:
    """List all teams (``origin``: the node whose session they belong to, multi-host sync)."""
    teams = _resolve_cc_pids(await repo.list_teams(
        origins=None if origin is None else (origin,), project_id=project_id or None, status=status,
    ))
    return APIListResponse(data=teams, total=len(teams))


@router.get("/dashboard/summary", response_model=DashboardSummaryResponse)
async def get_dashboard_summary(
    origin: TeamOrigin = None,
    current: bool = Query(False, description="List only teams that are active, at work or with open tasks"),
    recent_members: RecentMembers = None,
    repo: StorageRepository = Depends(get_scoped_repository),
) -> DashboardSummaryResponse:
    """Read the team counts and card members for the Dashboard overview."""
    which = TeamFilter(origin=origin, project_scope=repo._project_scope)
    return DashboardSummaryResponse(
        data=await dashboard_summary(repo.db_url, which, current_only=current, recent_members=recent_members),
        totals=await dashboard_totals(repo.db_url, which),
    )


@router.get("/dashboard/live-agents", response_model=APIResponse[list[LiveAgentTeam]])
async def get_live_agents(
    origin: TeamOrigin = None,
    project_id: str | None = None,
    team_id: str = Query("", description="Only this team; empty: every active team"),
    recent_members: RecentMembers = None,
    repo: StorageRepository = Depends(get_scoped_repository),
) -> APIResponse[list[LiveAgentTeam]]:
    """Read members of active teams for the Agent Live and project pages, each with what it
    was sent to do and its latest step."""
    which = TeamFilter(
        origin=origin, project_scope=repo._project_scope, project_id=project_id or "", team_id=team_id,
        status=TeamStatus.ACTIVE,
    )
    teams = await live_agents(repo.db_url, which, recent_members=recent_members)
    await add_member_work(repo.db_url, [member for team in teams for member in team.agents])
    return APIResponse(data=teams)


@router.get("/dashboard/names", response_model=APIListResponse[TeamName])
async def get_team_names(
    origin: TeamOrigin = None,
    project_id: TeamProject = "",
    status: TeamStatus | None = Query(None, description="Only teams of this status"),
    limit: int = Query(200, ge=1, le=500, description="The newest this many; total counts every match"),
    repo: StorageRepository = Depends(get_scoped_repository),
) -> APIListResponse[TeamName]:
    """Teams by name, newest first: what the pages' team pickers offer."""
    which = TeamFilter(origin=origin, project_scope=repo._project_scope, project_id=project_id, status=status)
    names, total = await team_names(repo.db_url, which, limit=limit)
    return APIListResponse(data=names, total=total)


# NOTE: POST /api/teams retired 2026-07-27 together with the `team_create` MCP tool.
# A team minted here was born broken: its config carried no `kind` key, so it fell
# outside the reaper's workflow/session exemptions, and CC never creates a matching
# ~/.claude/teams/<name>/ directory — the liveness probe closed it on the next cycle.
# Teams are created by the hook chain (SubagentStart auto-enrolment / workflow ingest),
# which stamps the right `kind`. Tests build teams straight through the repository.


@router.get("/{team_id}", response_model=APIResponse[Team])
async def get_team(
    team_id: str,
    manager: TeamManager = Depends(get_manager),
) -> APIResponse[Team]:
    """Get team details."""
    team = await manager.get_team(team_id)
    return APIResponse(data=_resolve_cc_pids([team])[0])


@router.put("/{team_id}", response_model=APIResponse[Team])
async def update_team(
    team_id: str,
    body: TeamUpdate,
    manager: TeamManager = Depends(get_manager),
    repo: StorageRepository = Depends(get_repository),
) -> APIResponse[Team]:
    """Update team (set orchestration mode/status)."""
    if body.mode is not None:
        team = await manager.set_mode(team_id, body.mode)
    else:
        team = await manager.get_team(team_id)

    # A13: Auto-set busy members to idle when team is marked completed
    if body.status == "completed":

        team = await repo.update_team(team.id, status="completed", completed_at=utc_now())
        agents = await repo.list_agents(team.id)
        for agent in agents:
            if agent.status == AgentStatus.BUSY:
                await repo.update_agent(agent.id, status="offline", current_task=None)
    elif body.status is not None:
        team = await repo.update_team(team.id, status=body.status)

    # 项目归属改派/解绑（空串=解绑，等自动归属按权威路径重绑）。校验目标项目存在，
    # 防手滑写入不存在的 id 造成幽灵归属。
    if body.project_id is not None:
        target = body.project_id.strip()
        if target and await repo.get_project(target) is None:
            raise HTTPException(status_code=404, detail=f"项目不存在: {target}")
        team = await repo.update_team(team.id, project_id=target or None)

    return APIResponse(data=team, message="团队更新成功")


@router.delete("/{team_id}", response_model=APIResponse[bool])
async def delete_team(
    team_id: str,
    manager: TeamManager = Depends(get_manager),
) -> APIResponse[bool]:
    """Delete a team."""
    result = await manager.delete_team(team_id)
    return APIResponse(data=result, message="团队删除成功")


@router.get("/{team_id}/status", response_model=APIResponse[TeamStatusSummary])
async def get_status(
    team_id: str,
    manager: TeamManager = Depends(get_manager),
) -> APIResponse[TeamStatusSummary]:
    """Get team status summary."""
    status = await manager.get_status(team_id)
    return APIResponse(data=status)


@router.get("/{team_id}/briefing")
async def team_briefing(
    team_id: str,
    manager: TeamManager = Depends(get_manager),
    repo: StorageRepository = Depends(get_repository),
    hook_translator: HookTranslator = Depends(get_hook_translator),
) -> dict[str, Any]:
    """Get team panoramic briefing — understand full team status in one call.

    Aggregates team info, member status, recent events, recent meetings, pending tasks, and action hints.
    """
    # 1. Team basic info (supports name or id lookup)
    team = await manager.get_team(team_id)

    # 2. Agent list (with status and current_task)
    agents = await repo.list_agents(team.id)

    # 3. Recent 10 events for THIS team (was a global feed — a "team briefing"
    #    that hands back every other team's events is noise, and on a busy OS the
    #    10-row window was routinely filled by strangers).
    events = await repo.list_events(limit=10, team_ids=[team.id])

    # 4. Most recent meeting
    meetings = await repo.list_meetings(team.id)
    recent_meeting = meetings[0] if meetings else None

    # 5. Incomplete tasks (pending + running + blocked)
    all_tasks = await repo.list_tasks(team.id)
    pending_tasks = [
        t
        for t in all_tasks
        if t.status in (TaskStatus.PENDING, TaskStatus.RUNNING, TaskStatus.BLOCKED)
    ]
    # Sort: ready tasks (pending/running) first, blocked last
    ready_tasks = [t for t in pending_tasks if t.status != TaskStatus.BLOCKED]
    blocked_tasks = [t for t in pending_tasks if t.status == TaskStatus.BLOCKED]
    pending_tasks = ready_tasks + blocked_tasks

    # 6. Generate _hints suggestion text
    idle_agents = [a for a in agents if a.status == AgentStatus.WAITING]
    busy_agents = [a for a in agents if a.status == AgentStatus.BUSY]
    hints: list[str] = []
    if idle_agents:
        names = ", ".join(a.name for a in idle_agents)
        hints.append(f"{len(idle_agents)}个agent空闲，可分配任务: {names}")
    if busy_agents:
        descs = ", ".join(f"{a.name}({a.current_task or '无描述'})" for a in busy_agents)
        hints.append(f"{len(busy_agents)}个agent工作中: {descs}")
    if ready_tasks or blocked_tasks:
        hints.append(f"{len(ready_tasks)}个任务可执行，{len(blocked_tasks)}个被阻塞")
    if not agents:
        hints.append("团队暂无成员，直接派发即可（自动收编入队）")

    # 7. Context-aware hints. 只报"你看不到的状态事实"，不写常识动作提醒——
    #    "空闲成员过多该回收""该开会讨论方向"这类删掉也不会让读者行为变差（2026-07-28 用户裁定）。
    #    Agent 的 team_name 参数已废弃且被忽略，文案不得再出现该用法。
    if idle_agents and ready_tasks:
        hints.append("[规则] 有空闲agent和待办任务，可用 SendMessage(to='<成员名>') 续派并行推进")

    # 8. File hotspot detection (files edited by multiple agents)
    file_hotspots = hook_translator.get_file_hotspots(window_minutes=10)
    if file_hotspots:
        hotspot_desc = ", ".join(
            f"{h['file_path']}({'+'.join(h['agents'])})" for h in file_hotspots[:3]
        )
        hints.append(f"文件编辑热点: {hotspot_desc}")

    return {
        "success": True,
        "data": {
            "team": {
                "id": team.id,
                "name": team.name,
                "mode": team.mode.value if hasattr(team.mode, "value") else str(team.mode),
            },
            "agents": [
                {
                    "name": a.name,
                    "role": a.role,
                    "status": a.status.value if hasattr(a.status, "value") else str(a.status),
                    "current_task": a.current_task,
                    "source": a.source,
                }
                for a in agents
            ],
            "recent_events": [
                {
                    "type": e.type.value if hasattr(e.type, "value") else str(e.type),
                    "source": e.source,
                    "timestamp": e.timestamp.isoformat() if e.timestamp else None,
                    "data": e.data,
                }
                for e in events
            ],
            "recent_meeting": {
                "id": recent_meeting.id,
                "topic": recent_meeting.topic,
                "status": recent_meeting.status.value
                if hasattr(recent_meeting.status, "value")
                else str(recent_meeting.status),
                "created_at": recent_meeting.created_at.isoformat()
                if recent_meeting.created_at
                else None,
            }
            if recent_meeting
            else None,
            "pending_tasks": [
                {
                    "id": t.id,
                    "title": t.title,
                    "status": t.status.value if hasattr(t.status, "value") else str(t.status),
                    "assigned_to": t.assigned_to,
                    "depends_on": t.depends_on,
                    "depth": t.depth,
                    "parent_id": t.parent_id,
                }
                for t in pending_tasks
            ],
            "file_hotspots": file_hotspots,
            "_hints": "; ".join(hints),
        },
    }


def _card_tool_name(tool_name: str) -> str:
    """`mcp__<server>__<tool>` -> `<tool>`: the server prefix only crowds the member card."""
    if tool_name.startswith("mcp__"):
        parts = tool_name.split("__", 2)
        if len(parts) == 3 and parts[2]:
            return parts[2]
    return tool_name


@router.get("/{team_id}/agent-intents")
async def get_agent_intents(
    team_id: str,
    repo: StorageRepository = Depends(get_repository),
) -> dict[str, Any]:
    """What each busy agent in the team is doing now, for the Dashboard member card.

    Read from the agent's latest ``agent_activities`` row, which PreToolUse writes
    for every tool call. The response shape is the member card's data contract
    (dashboard ``AgentIntent``); a busy agent with no activity yet gets blank fields.
    Historical ``intent.agent_working`` events are no longer consulted or written.
    """
    agents = await repo.list_agents(team_id)
    busy_agents = [a for a in agents if a.status == AgentStatus.BUSY]

    intents: list[dict] = []
    for agent in busy_agents:
        latest = await repo.list_activities(agent.id, limit=1)
        activity = latest[0] if latest else None
        intents.append(
            {
                "agent_id": agent.id,
                "agent_name": agent.name,
                "tool_name": activity.tool_name if activity else "",
                "intent_summary": (
                    f"正在使用 {_card_tool_name(activity.tool_name)}" if activity else ""
                ),
                "input_preview": activity.input_summary[:100] if activity else "",
                "timestamp": (
                    activity.timestamp.isoformat()
                    if activity and activity.timestamp
                    else None
                ),
            }
        )

    return {"success": True, "data": intents}


@router.post("/{team_id}/failure-analysis")
@route_surface(RouteSurface.shared(offline_ok=True))
async def failure_analysis(
    team_id: str,
    body: dict[str, Any],
    repo: StorageRepository = Depends(get_repository),
) -> dict[str, Any]:
    """Perform failure alchemy analysis on failed tasks.

    Extracts defense rules, training cases, and improvement proposals.
    """
    task_id = body.get("task_id", "")
    if not task_id:
        return {"success": False, "error": "task_id is required"}

    alchemist = FailureAlchemist(repo)
    result = await alchemist.process_failure(task_id, team_id)
    return {"success": True, "data": result}
