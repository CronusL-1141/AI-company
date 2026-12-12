import { useQuery } from '@tanstack/react-query';
import { originParam } from '@/lib/nodes';
import type { Agent, APIResponse, Team } from '@/types';
import { apiFetch } from './client';
import { TEAM_DASHBOARD_SUMMARY, TEAM_LIVE_AGENTS } from './teamOverviewKeys';

export type TeamOverviewAgent = Pick<Agent,
  | 'id' | 'team_id' | 'name' | 'role' | 'status'
  | 'origin_node' | 'session_id' | 'harness' | 'last_active_at' | 'current_task'
  | 'ctx_pct' | 'ctx_tokens' | 'ctx_window' | 'ctx_tier'
>;

interface LiveTeam {
  id: string;
  name: string;
  agents: TeamOverviewAgent[];
}

export interface DashboardTeamSummary extends LiveTeam {
  project_id?: string | null;
  status: Team['status'];
  origin_node?: string;
  agent_count: number;
  hook_agent_count: number;
  active_task_count: number;
  completed_task_count: number;
}

export function useDashboardSummary(node: string | null) {
  const params = new URLSearchParams(originParam(node));
  return useQuery({
    queryKey: [TEAM_DASHBOARD_SUMMARY, node],
    queryFn: ({ signal }) => apiFetch<APIResponse<DashboardTeamSummary[]>>(
      `/api/teams/dashboard/summary?${params}`, { signal },
    ),
  });
}

export function useLiveTeamAgents(node: string | null, projectId?: string) {
  const params = new URLSearchParams(originParam(node));
  if (projectId) params.set('project_id', projectId);
  return useQuery({
    queryKey: [TEAM_LIVE_AGENTS, node, projectId],
    queryFn: ({ signal }) => apiFetch<APIResponse<LiveTeam[]>>(
      `/api/teams/dashboard/live-agents?${params}`, { signal },
    ),
    refetchInterval: 30_000,
    staleTime: 20_000,
  });
}
