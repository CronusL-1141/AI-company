import { useQuery } from '@tanstack/react-query';
import { apiFetch } from './client';
import { FALLBACK_REFRESH_MS } from './refreshRules';
import type { Team, APIListResponse } from '../types';

export type TeamName = Pick<Team, 'id' | 'name' | 'project_id' | 'status'>;

/** One project's active teams in full. Finished ones are paged: useProjectSessionRuns. */
export function useActiveTeams(projectId: string) {
  return useQuery({
    queryKey: ['teams', { projectId, status: 'active' }],
    queryFn: () => apiFetch<APIListResponse<Team>>(
      `/api/teams?project_id=${encodeURIComponent(projectId)}&status=active`,
    ),
    // A service that does not know these filters answers with every team.
    select: (page) => page.data.filter((team) => team.project_id === projectId && team.status === 'active'),
    enabled: !!projectId,
    refetchInterval: FALLBACK_REFRESH_MS,
  });
}

/**
 * The newest teams by name, for a team picker ('' for every project); `total` counts
 * the ones left out too. Pass `enabled` false until the picker can be opened.
 */
export function useTeamNames(projectId: string, enabled = true) {
  return useQuery({
    queryKey: ['team-names', projectId],
    queryFn: () => apiFetch<APIListResponse<TeamName>>(
      `/api/teams/dashboard/names${projectId ? `?project_id=${encodeURIComponent(projectId)}` : ''}`,
    ),
    enabled,
    refetchInterval: FALLBACK_REFRESH_MS,
  });
}
