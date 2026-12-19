import { useQuery } from '@tanstack/react-query';
import { apiFetch } from './client';

export interface ReportMeta {
  id: string;
  filename: string;
  author: string;
  topic: string;
  /** The heading the report opens with; empty (or absent from an older service) when it opens with anything else. */
  title?: string;
  report_type: string;
  date: string;
  size_bytes: number;
  project_id?: string;
  task_id?: string;
  team_id?: string;
}

export interface ReportDetail extends ReportMeta {
  content: string;
}

/** The most the service lists in one answer (GET /api/reports, limit le=200). */
export const REPORTS_MOST = 200;

/** The newest reports, of one project or all; `topic` keeps those whose topic contains it. */
export function useReports({ projectId = '', topic = '', limit, enabled = true }: {
  projectId?: string; topic?: string; limit: number; enabled?: boolean;
}) {
  const params = new URLSearchParams({ limit: String(limit) });
  if (projectId) params.set('project_id', projectId);
  if (topic) params.set('topic', topic);
  return useQuery({
    queryKey: ['reports', projectId, topic, limit],
    queryFn: () => apiFetch<ReportMeta[]>(`/api/reports?${params}`),
    enabled,
    // Asking for more keeps the rows already shown in place; another project's or search's never stand in.
    placeholderData: (previous, query) => (
      query?.queryKey[1] === projectId && query.queryKey[2] === topic ? previous : undefined),
  });
}

export function useReportDetail(reportId: string | null) {
  return useQuery({
    queryKey: ['reports', 'detail', reportId],
    queryFn: () => apiFetch<ReportDetail>(`/api/reports/${reportId!}`),
    enabled: !!reportId,
  });
}
