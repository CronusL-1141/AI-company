import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { apiFetch } from '@/api/client';

/** Wake push switches and status (GET/PUT /api/settings/wake-push). */

export type WakeHost = 'claude-code' | 'codex';

export interface WakePushHost {
  enabled: boolean;
  available: boolean;
  /** Why wake push cannot run for this host here; "" when it can. */
  unavailable_reason: string;
  /** Switch on and available: pushes run. */
  live: boolean;
  attempts_24h: number;
  stages_24h: Record<string, number>;
  reasons_24h: Record<string, number>;
  health: 'ok' | 'degraded' | 'idle';
}

export interface WakePushStatus {
  hosts: Record<WakeHost, WakePushHost>;
  changes: { at: string; host: WakeHost; enabled: boolean }[];
  window_hours: number;
}

const KEY = ['settings', 'wake-push'];

export function useWakePush() {
  return useQuery({
    queryKey: KEY,
    queryFn: () => apiFetch<WakePushStatus>('/api/settings/wake-push'),
    staleTime: 30_000,
  });
}

export function useSetWakePush() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ host, enabled }: { host: WakeHost; enabled: boolean }) =>
      apiFetch<WakePushStatus>('/api/settings/wake-push', {
        method: 'PUT',
        body: JSON.stringify(host === 'claude-code' ? { cc_enabled: enabled } : { codex_enabled: enabled }),
      }),
    onSuccess: (data) => qc.setQueryData(KEY, data),
  });
}
