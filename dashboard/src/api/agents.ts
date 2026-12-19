import { useQuery } from '@tanstack/react-query';
import { apiFetch } from './client';
import type { Agent, APIListResponse } from '../types';

export function useAgents(teamId: string) {
  return useQuery({
    queryKey: ['teams', teamId, 'agents'],
    queryFn: () => apiFetch<APIListResponse<Agent>>(`/api/teams/${teamId}/agents`),
    enabled: !!teamId,
  });
}
