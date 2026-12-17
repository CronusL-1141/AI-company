import { useQuery } from '@tanstack/react-query';
import { originParam } from '@/lib/nodes';
import type { Agent, APIResponse, Team } from '@/types';
import { apiFetch } from './client';
import { FALLBACK_REFRESH_MS } from './refreshRules';
import { TEAM_DASHBOARD_SUMMARY, TEAM_LIVE_AGENTS, TEAM_RECENT_MEMBERS } from './teamOverviewKeys';

export type TeamOverviewAgent = Pick<Agent,
  | 'id' | 'team_id' | 'name' | 'role' | 'status'
  | 'origin_node' | 'session_id' | 'harness' | 'last_active_at' | 'current_task'
  | 'ctx_pct' | 'ctx_tokens' | 'ctx_window' | 'ctx_tier' | 'cc_tool_use_id' | 'created_at'
>;

interface LiveTeam {
  id: string;
  name: string;
  /** Every member, listed or not. */
  agent_count: number;
  leader_count: number;
  /** The working members, and the latest others where they were asked for. */
  agents: TeamOverviewAgent[];
}

export interface DashboardTeamSummary extends LiveTeam {
  project_id?: string | null;
  status: Team['status'];
  origin_node?: string;
  hook_agent_count: number;
  active_task_count: number;
  completed_task_count: number;
}

/** Counts over every team, finished ones included. */
export interface DashboardTotals {
  team_count: number;
  agent_count: number;
  hook_agent_count: number;
  active_task_count: number;
  completed_task_count: number;
}

/** Other members listed per team besides the working ones: a session's team keeps hundreds. */
const RECENT_MEMBERS = 10;

/** The teams something is going on in, and the counts over all teams. */
export function useDashboardSummary(node: string | null) {
  const params = new URLSearchParams({ ...originParam(node), current: 'true', recent_members: String(RECENT_MEMBERS) });
  return useQuery({
    queryKey: [TEAM_DASHBOARD_SUMMARY, node],
    queryFn: ({ signal }) => apiFetch<APIResponse<DashboardTeamSummary[]> & { totals: DashboardTotals }>(
      `/api/teams/dashboard/summary?${params}`, { signal },
    ),
    refetchInterval: FALLBACK_REFRESH_MS,
  });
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
 * The latest members of the active teams (or of one) besides the working ones. Many rows
 * that hardly change, so no event refreshes them.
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
