import { useQuery } from '@tanstack/react-query';
import { apiFetch } from './client';
import { FALLBACK_REFRESH_MS } from './refreshRules';
import type { APIListResponse, AgentActivity } from '@/types';

export type { AgentActivity };

export function useAgentActivities(agentId?: string, limit = 50) {
  return useQuery({
    queryKey: ['activities', agentId, limit],
    queryFn: () =>
      apiFetch<APIListResponse<AgentActivity>>(
        `/api/agents/${agentId}/activities?limit=${limit}`,
      ),
    enabled: !!agentId,
    refetchInterval: FALLBACK_REFRESH_MS,
  });
}

export type ActivityRow = Pick<AgentActivity,
  'id' | 'agent_id' | 'agent_name' | 'tool_name' | 'input_summary' | 'timestamp' | 'duration_ms' | 'status'>;

/** The latest rows of a team's activity table, without what it does not show. */
export function useTeamActivities(teamId: string) {
  return useQuery({
    queryKey: ['team-activities', teamId],
    queryFn: () =>
      apiFetch<APIListResponse<ActivityRow>>(
        `/api/teams/${teamId}/activities?limit=100&fields=row`,
      ),
    enabled: !!teamId,
    refetchInterval: 30_000,
  });
}
