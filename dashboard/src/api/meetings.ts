import { keepPreviousData, useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { apiFetch } from './client';
import type { Meeting, MeetingMessage, APIResponse, APIListResponse } from '@/types';

/** `total` counts the matching meetings, `by_status` those of the project in every status. */
export interface MeetingPage extends APIListResponse<Meeting> {
  by_status: Partial<Record<Meeting['status'], number>>;
}

export const MEETINGS_PER_PAGE = 60;

/** Meetings of every team, newest first. */
export function useMeetings({ projectId, status, page }: {
  projectId?: string; status?: Meeting['status']; page: number;
}) {
  const params = new URLSearchParams({ limit: String(MEETINGS_PER_PAGE), offset: String(page * MEETINGS_PER_PAGE) });
  if (projectId) params.set('project_id', projectId);
  if (status) params.set('status', status);
  return useQuery({
    queryKey: ['meetings', 'list', projectId, status, page],
    queryFn: () => apiFetch<MeetingPage>(`/api/meetings?${params}`),
    placeholderData: keepPreviousData,
  });
}

export function useMeeting(meetingId: string) {
  return useQuery({
    queryKey: ['meetings', meetingId],
    queryFn: () => apiFetch<APIResponse<Meeting>>(`/api/meetings/${meetingId}`),
    enabled: !!meetingId,
  });
}

export function useMeetingMessages(meetingId: string) {
  return useQuery({
    queryKey: ['meetings', meetingId, 'messages'],
    queryFn: () =>
      apiFetch<APIListResponse<MeetingMessage>>(
        `/api/meetings/${meetingId}/messages`,
      ),
    enabled: !!meetingId,
  });
}

export function useCreateMeeting() {
  const qc = useQueryClient();
  return useMutation({
    // The topic is one line; the agenda keeps its lines and comes back as meta_json.agenda.
    mutationFn: ({
      team_id,
      topic,
      participants,
      agenda,
    }: {
      team_id: string;
      topic: string;
      participants?: string[];
      agenda?: string;
    }) =>
      apiFetch<APIResponse<Meeting>>(`/api/teams/${team_id}/meetings`, {
        method: 'POST',
        body: JSON.stringify({ topic, participants: participants ?? [], ...(agenda ? { agenda } : {}) }),
      }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ['meetings'] });
    },
  });
}

