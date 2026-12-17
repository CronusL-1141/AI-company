import { useQuery } from '@tanstack/react-query';
import { apiFetch } from './client';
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
    // Tool calls refresh it (useRealtimeEvents); this covers a lost connection.
    refetchInterval: 30_000,
  });
}

/** The latest rows of a team's activity table: as many as it shows, without what it does not. */
export function useTeamActivities(teamId: string) {
  return useQuery({
    queryKey: ['team-activities', teamId],
    queryFn: () =>
      apiFetch<{ data: AgentActivity[] }>(
        `/api/teams/${teamId}/activities?limit=50&fields=row`,
      ),
    enabled: !!teamId,
    refetchInterval: 30_000,
  });
}
