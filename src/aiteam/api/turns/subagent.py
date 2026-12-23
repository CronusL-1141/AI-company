"""The context a sub-agent starts with: OS conventions, who it is, the direction memories, its task's memos."""

from __future__ import annotations

from aiteam.api.turns.brief import direction_memories
from aiteam.api.turns.facts import Session, SubagentStart
from aiteam.hooks import hook_core, inject_subagent_context
from aiteam.services.notices.detectors.registration import resolve_project_id
from aiteam.storage.repository import StorageRepository


async def context(repo: StorageRepository, session: Session, start: SubagentStart) -> str:
    """Asked after the start was recorded, so the agent's own row is there to name."""
    agent = await repo.find_agent_by_cc_id(start.agent_id) if start.agent_id else None
    if agent is None and session.id and start.agent_name:
        agent = await repo.find_agent_by_session(session.id, start.agent_name)
    folder = session.project_dir or session.cwd
    project_id, _real = await resolve_project_id(repo, folder)
    memos = []
    if start.task_id:
        memos, _total = await repo.page_task_memos(
            start.task_id, newest_first=True, limit=inject_subagent_context.RECENT_MEMOS)
    return inject_subagent_context.compose(
        hook_core._sanitize_inline, agent_name=start.agent_name,
        agent_id=agent.id if agent else "", team_id=(agent.team_id or "") if agent else "",
        direction=inject_subagent_context.memory_lines(
            hook_core, await direction_memories(repo, project_id, folder)),
        memos=[{"type": memo.memo_type, "content": memo.content} for memo in reversed(memos)],
        teams=list(start.teams))
