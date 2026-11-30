"""AI Team OS — Agent management routes."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query

from aiteam.api import agent_reuse
from aiteam.api.deps import get_event_bus, get_manager, get_repository
from aiteam.api.event_bus import EventBus
from aiteam.api.schemas import AgentCreate, AgentStatusUpdate, APIResponse
from aiteam.clock import utc_now
from aiteam.orchestrator.team_manager import TeamManager
from aiteam.storage.repository import StorageRepository
from aiteam.text_safety import clean_text
from aiteam.types import Agent, AgentStatus, RouteSurface, TaskStatus

router = APIRouter(tags=["agents"])
# Sync face of these routes (aiteam.sync.surface): Agents belong to the node their session runs on.
ROUTE_SURFACE = RouteSurface.session()


@router.get(
    "/api/teams/{team_id}/agents",
)
async def list_agents(
    team_id: str,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    manager: TeamManager = Depends(get_manager),
) -> dict[str, Any]:
    """List Agents in a team (P1.B: paginated to prevent 254-agent token explosion)."""
    all_agents = await manager.list_agents(team_id)
    paged = all_agents[offset: offset + limit]
    return {
        "success": True,
        "data": [a.model_dump() if hasattr(a, "model_dump") else dict(a) for a in paged],
        "total": len(all_agents),
        "limit": limit,
        "offset": offset,
        "has_more": (offset + limit) < len(all_agents),
    }


@router.post(
    "/api/teams/{team_id}/agents",
    status_code=201,
)
async def add_agent(
    team_id: str,
    body: AgentCreate,
    manager: TeamManager = Depends(get_manager),
    repo: StorageRepository = Depends(get_repository),
) -> dict[str, Any]:
    """Add Agent to team, returning agent info and team snapshot.

    Dedup: same-name agents not allowed within a team. If a same-name agent exists,
    update its info and return (overriding hook auto-registered placeholder data).
    """
    team = await manager.get_team(team_id)
    existing_agents = await repo.list_agents(team.id)
    existing = next((a for a in existing_agents if a.name == body.name), None)

    # If role contains " — "，auto-split into role + current_task
    effective_role = body.role
    auto_task: str | None = None
    if body.role and " — " in body.role:
        parts = body.role.split(" — ", 1)
        effective_role = parts[0].strip()
        auto_task = parts[1].strip()

    if existing:
        # Same-name agent exists (possibly hook auto-registered) -> update instead of create
        update_fields: dict[str, object] = {
            "status": "busy",
            "last_active_at": utc_now(),
        }
        if effective_role:
            update_fields["role"] = effective_role
        if auto_task:
            update_fields["current_task"] = auto_task
        if body.system_prompt:
            update_fields["system_prompt"] = body.system_prompt
        if body.model:
            update_fields["model"] = body.model
        # Mark as api source (MCP registration takes priority over hook auto-registration)
        update_fields["source"] = "api"
        agent = await repo.update_agent(existing.id, **update_fields)
    else:
        agent = await manager.add_agent(
            team_name=team_id,
            name=body.name,
            role=effective_role,
            system_prompt=body.system_prompt,
            model=body.model,
        )
        # Registered means working — default to busy
        update_kwargs: dict[str, object] = {"status": "busy", "last_active_at": utc_now()}
        if auto_task:
            update_kwargs["current_task"] = auto_task
        await repo.update_agent(agent.id, **update_kwargs)

    # 模型治理软提示（普通模式专用，绝不拦截——用户 2026-07-10 裁定）：
    # model 不在文件真相源清单时附提示；ultracode/workflow agent 不走此端点，天然零约束。
    model_hint = ""
    if body.model:
        try:
            from aiteam.api.model_discovery import scan_available_models

            known = {m["model"] for m in scan_available_models()}
            if known and body.model not in known:
                model_hint = (
                    f"提示：模型 '{body.model}' 未在本机任何 CC 会话中出现过"
                    f"（可用清单见 /api/models/available），请确认拼写或账号权限。已照常注册，不拦截。"
                )
        except Exception:  # noqa: BLE001
            pass

    # Get team snapshot: all agents, pending tasks, and recent meetings
    team = await manager.get_team(team_id)
    all_agents = await repo.list_agents(team.id)
    all_tasks = await repo.list_tasks(team.id)
    pending_tasks = [t for t in all_tasks if t.status in (TaskStatus.PENDING, TaskStatus.RUNNING)]

    # Most recent meeting
    meetings = await repo.list_meetings(team.id)
    recent_meeting = meetings[0] if meetings else None

    # Build teammates list (excluding newly registered self)
    teammates = [
        {
            "name": a.name,
            "role": a.role,
            "status": a.status.value if hasattr(a.status, "value") else str(a.status),
            "current_task": a.current_task,
        }
        for a in all_agents
        if a.id != agent.id
    ]

    return {
        "success": True,
        "data": agent.model_dump(mode="json"),
        "message": "Agent添加成功" + (f"（{model_hint}）" if model_hint else ""),
        "model_hint": model_hint,
        "teammates": teammates,
        "team_snapshot": {
            "agents": [
                {
                    "name": a.name,
                    "status": a.status.value if hasattr(a.status, "value") else str(a.status),
                }
                for a in all_agents
            ],
            "pending_tasks": [
                {
                    "id": t.id,
                    "title": t.title,
                    "status": t.status.value if hasattr(t.status, "value") else str(t.status),
                    "assigned_to": t.assigned_to,
                }
                for t in pending_tasks
            ],
            "recent_meeting": {
                "id": recent_meeting.id,
                "topic": recent_meeting.topic,
                "status": recent_meeting.status.value
                if hasattr(recent_meeting.status, "value")
                else str(recent_meeting.status),
            }
            if recent_meeting
            else None,
        },
    }


@router.get("/api/agents/whoami")
async def whoami(
    cc_agent_id: str = Query(default="", description="CC internal agentId (SubagentStart payload)"),
    session_id: str = Query(default="", description="Caller's CC session id"),
    name: str = Query(default="", description="Agent name (agent_type)"),
    repo: StorageRepository = Depends(get_repository),
) -> dict[str, Any]:
    """Resolve "which OS agent am I?" for a sub-agent.

    Replaces the `os-register` self-registration ritual: agents are enrolled
    automatically by the SubagentStart hook, so all a sub-agent needs is its own
    row's id. Three lookups, most authoritative first:

      1. cc_agent_id  → agents.cc_tool_use_id (exact, survives renames)
      2. session_id + name → the row the hook created for this spawn
      3. name only → newest matching row (last resort; may be ambiguous)

    Returns ``{"found": false}`` rather than 404 so callers can degrade quietly.
    """
    # Stored names are cleaned at the hook entry (the single-line rule); the caller
    # passes the name the host gave it, so compare the cleaned form.
    name = clean_text(name)
    agent = None
    matched_by = ""
    if cc_agent_id:
        agent = await repo.find_agent_by_cc_id(cc_agent_id)
        matched_by = "cc_agent_id" if agent else ""
    if agent is None and session_id and name:
        agent = await repo.find_agent_by_session(session_id, name)
        matched_by = "session+name" if agent else ""
    if agent is None and name:
        candidates: list[Agent] = []
        for team in await repo.list_teams():
            candidates.extend(a for a in await repo.list_agents(team.id) if a.name == name)
        candidates.sort(key=lambda a: a.created_at or datetime.min, reverse=True)
        if candidates:
            agent = candidates[0]
            matched_by = "name"
    if agent is None:
        return {"success": True, "found": False}
    return {
        "success": True,
        "found": True,
        "matched_by": matched_by,
        "agent_id": agent.id,
        "name": agent.name,
        "team_id": agent.team_id,
        "role": agent.role,
    }


@router.get("/api/agents/reuse-recommend")
async def reuse_recommend(
    project_id: str = Query(default=""),
    query: str = Query(default=""),
    keywords: str = Query(default=""),
    session_id: str = Query(default=""),
    limit: int = Query(default=10, ge=1, le=50),
    repo: StorageRepository = Depends(get_repository),
) -> dict[str, Any]:
    """Recommend whether to reuse an existing sub-agent for a follow-up task.

    Gathers prior sub-agents in scope (a project, or all teams when project_id is
    empty), scores same-domain match against the query, infers reachability from
    the P1 context watermark + session, and returns a ranked candidate list plus a
    four-way default recommendation: reuse (below the reuse line), reuse_small_only
    (between the two lines: one local change or a question), slim_then_reuse (at or
    above the hand-off line: it writes a handoff summary, a fresh agent takes over)
    or spawn_new. The lines are hook_core's; the tool only recommends, the Leader
    decides. See docs/agent-reuse-watermark-design.md §5.
    """
    if project_id:
        teams = await repo.list_teams_by_project(project_id)
    else:
        teams = await repo.list_teams()

    agents: list[Agent] = []
    for team in teams:
        agents.extend(await repo.list_agents(team.id))

    result = agent_reuse.build_recommendations(
        agents=agents,
        query_text=f"{query} {keywords}".strip(),
        now=utc_now(),
        caller_session_id=session_id or None,
        limit=limit,
    )
    return {"success": True, **result}


@router.delete(
    "/api/agents/{agent_id}",
    response_model=APIResponse[bool],
)
async def remove_agent(
    agent_id: str,
    manager: TeamManager = Depends(get_manager),
    event_bus: EventBus = Depends(get_event_bus),
) -> APIResponse[bool]:
    """Remove Agent (needs to find team via agent_id)."""
    # Delete directly via repository
    repo = manager._repo
    # Get Agent info first for event emission
    agent = await repo.get_agent(agent_id)
    if agent is None:
        from aiteam.api.exceptions import NotFoundError

        msg = f"Agent '{agent_id}' 不存在"
        raise NotFoundError(msg)
    result = await repo.delete_agent(agent_id)
    if result:
        await event_bus.emit(
            "agent.removed",
            f"agent:{agent_id}",
            {"agent_id": agent_id, "team_id": agent.team_id, "name": agent.name},
        )
    return APIResponse(data=True, message="Agent移除成功")


@router.put(
    "/api/agents/{agent_id}/status",
    response_model=APIResponse[Agent],
)
async def update_agent_status(
    agent_id: str,
    body: AgentStatusUpdate,
    repo: StorageRepository = Depends(get_repository),
    event_bus: EventBus = Depends(get_event_bus),
) -> APIResponse[Agent]:
    """Update Agent status."""
    update_kwargs: dict[str, object] = {"status": AgentStatus(body.status)}
    if body.current_task is not None:
        update_kwargs["current_task"] = body.current_task
    agent = await repo.update_agent(agent_id, **update_kwargs)
    await event_bus.emit(
        "agent.status_changed",
        f"agent:{agent_id}",
        {"agent_id": agent_id, "team_id": agent.team_id, "status": body.status},
    )
    return APIResponse(data=agent, message="Agent状态更新成功")
