import { useQuery } from '@tanstack/react-query';
import { originParam } from '@/lib/nodes';
import type { Agent, APIResponse } from '@/types';
import { apiFetch } from './client';
import { TEAM_LIVE_AGENTS, TEAM_RECENT_MEMBERS } from './teamOverviewKeys';

/** A member's latest tool call (aiteam.types.AgentStep): the tool, its input summary cut short, when. */
export interface AgentStep {
  tool: string;
  target: string;
  at: string;
}

export type TeamOverviewAgent = Pick<Agent,
  | 'id' | 'team_id' | 'name' | 'role' | 'status'
  | 'origin_node' | 'session_id' | 'harness' | 'last_active_at' | 'current_task'
  | 'ctx_pct' | 'ctx_tokens' | 'ctx_window' | 'ctx_tier' | 'cc_tool_use_id' | 'created_at'
> & {
  /** The title of the dispatch that sent it; null for a leader and where none was recorded. */
  dispatch_title: string | null;
  /** Null when no tool call of it was recorded. */
  last_step: AgentStep | null;
};

export interface LiveTeam {
  id: string;
  name: string;
  /** When the team was formed: a session's team, when the session started. */
  created_at: string;
  /** Every member, listed or not. */
  agent_count: number;
  leader_count: number;
  /** The working members, and the latest others where they were asked for. */
  agents: TeamOverviewAgent[];
}

function liveAgentsPath(node: string | null, filters: Record<string, string | undefined>, recentMembers: number) {
  const params = new URLSearchParams({ ...originParam(node), recent_members: String(recentMembers) });
  for (const [name, value] of Object.entries(filters)) if (value) params.set(name, value);
  return `/api/teams/dashboard/live-agents?${params}`;
}

/** The active teams with their working members; the others are only counted. */
export function useLiveTeamAgents(node: string | null, projectId?: string) {
  return useQuery({
    queryKey: [TEAM_LIVE_AGENTS, node, projectId],
    queryFn: ({ signal }) => apiFetch<APIResponse<LiveTeam[]>>(
      liveAgentsPath(node, { project_id: projectId }, 0), { signal },
    ),
    refetchInterval: 30_000,
    staleTime: 20_000,
  });
}

/** Members not at work listed per team once something shows them. */
const OPENED_MEMBERS = 50;

/**
 * The latest members of the active teams (or of one) besides the working ones. Many rows that
 * change only as members come and go, so no write is pushed to them: an answer of the working
 * half with other members has them read again (refreshRules.ts followWorkingMembers).
 */
export function useRecentMembers(
  node: string | null, { projectId, teamId }: { projectId?: string; teamId?: string }, enabled: boolean,
) {
  return useQuery({
    queryKey: [TEAM_RECENT_MEMBERS, node, projectId, teamId],
    queryFn: ({ signal }) => apiFetch<APIResponse<LiveTeam[]>>(
      liveAgentsPath(node, { project_id: projectId, team_id: teamId }, OPENED_MEMBERS), { signal },
    ),
    // The live answer lists the working ones, and knows sooner who stopped.
    select: (answer) => answer.data.flatMap((team) => team.agents).filter((agent) => agent.status !== 'busy'),
    enabled,
    refetchInterval: 30_000,
  });
}

/** Both lists as one, each member once: the live answer is the newer one. */
export function mergeMembers(live: TeamOverviewAgent[], recent: TeamOverviewAgent[] | undefined): TeamOverviewAgent[] {
  return [...new Map([...(recent ?? []), ...live].map((agent) => [agent.id, agent])).values()];
}
