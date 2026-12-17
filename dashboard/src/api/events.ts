import { useQuery } from '@tanstack/react-query';
import { apiFetch } from './client';
import { FALLBACK_REFRESH_MS } from './refreshRules';
import type { Event, APIListResponse } from '../types';

export interface EventFilters {
  type?: string;
  type_prefix?: string;
  source?: string;
  limit?: number;
  project_id?: string;
  /** Only events of this node (multi-host sync); '' for those from before the cut-over. */
  origin?: string;
}

function eventsUrl(filters?: EventFilters) {
  const params = new URLSearchParams();
  if (filters?.type_prefix) params.set('type_prefix', filters.type_prefix);
  else if (filters?.type) params.set('type', filters.type);
  if (filters?.source) params.set('source', filters.source);
  if (filters?.limit) params.set('limit', String(filters.limit));
  if (filters?.project_id) params.set('project_id', filters.project_id);
  if (filters?.origin !== undefined) params.set('origin', filters.origin);
  const qs = params.toString();
  return `/api/events${qs ? `?${qs}` : ''}`;
}

export function useEvents(filters?: EventFilters) {
  return useQuery({
    queryKey: ['events', filters],
    queryFn: () => apiFetch<APIListResponse<Event>>(eventsUrl(filters)),
    refetchInterval: FALLBACK_REFRESH_MS,
  });
}

/** The latest 100 task failure analyses, then the latest 100 task failures. */
export function useFailureEvents(projectId?: string) {
  const params = new URLSearchParams({ limit: '100' });
  for (const type of ['task.failure_analyzed', 'task.failed']) params.append('each_type', type);
  if (projectId) params.set('project_id', projectId);
  return useQuery({
    queryKey: ['failure-events', projectId],
    queryFn: () => apiFetch<APIListResponse<Event>>(`/api/events?${params}`),
    select: (page) => page.data,
    refetchInterval: FALLBACK_REFRESH_MS,
  });
}
