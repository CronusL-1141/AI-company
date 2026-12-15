import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { ApiHttpError, apiFetch } from '@/api/client';
import type { APIResponse } from '@/types';

export type DesktopHost = 'cc' | 'codex';
export type DesktopAdapterAction = 'status' | 'connect' | 'disconnect' | 'repair' | 'forget' | 'detach';

/** Wire shape of the backend AdapterResult. Only public diagnostics reach settings. */
export interface DesktopAdapterResult {
  host: DesktopHost;
  root: string;
  ok: boolean;
  skipped?: boolean;
  reason: string;
  message: string;
  provider: 'source' | 'package' | 'plugin' | 'other' | 'none' | 'unknown';
  transport: 'stdio' | 'http' | 'none' | 'unknown';
  hook_version: string;
  changed: boolean;
  needs_reload: boolean;
  changes: string[];
  kept: string[];
}

export interface DesktopStatus {
  installed: boolean;
  build_id: string;
  running_build: string;
  target?: string | null;
  command: string;
  cli: string;
  message: string;
  hosts: DesktopAdapterResult[];
  resident?: DesktopResidentStatus;
}

export interface DesktopResidentStatus {
  enabled: boolean;
  available: boolean;
  registered: boolean;
  running: boolean;
  paused: boolean;
  reason: string;
  message: string;
}

const KEY = ['settings', 'desktop'];
const PATH = '/api/settings/desktop';

export function useDesktopSettings() {
  return useQuery({
    queryKey: KEY,
    queryFn: async ({ signal }) => {
      try {
        return (await apiFetch<{ data: DesktopStatus }>(PATH, { signal })).data ?? null;
      } catch (error) {
        if (error instanceof ApiHttpError && [404, 405].includes(error.status)) return null;
        throw error;
      }
    },
    retry: false,
  });
}

interface AdapterRequest {
  host: DesktopHost;
  root: string;
  action: DesktopAdapterAction;
}

export function useDesktopAdapter() {
  const client = useQueryClient();
  return useMutation({
    retry: false,
    // A settings action applies to the status the user just saw.
    networkMode: 'always',
    mutationFn: async (request: AdapterRequest) => {
      const { data: result } = await apiFetch<{ data: DesktopAdapterResult }>(PATH + '/adapter', {
        method: 'POST',
        body: JSON.stringify(request),
      }).finally(() => client.invalidateQueries({ queryKey: KEY }));
      const refreshedProfile = client.getQueryData<DesktopStatus | null>(KEY)?.hosts.find(
        (profile) => profile.host === result.host && profile.root === result.root,
      );
      return { result, refreshedProfile };
    },
  });
}

export function useSetDesktopResident() {
  return useMutation({
    retry: false,
    // A click is one attempt, even if the browser is offline when it is made.
    networkMode: 'always',
    mutationFn: async (enabled: boolean) => {
      const { data } = await apiFetch<APIResponse<{ accepted: true; message: string }>>(`${PATH}/resident`, {
        method: 'POST',
        body: JSON.stringify({ enabled }),
      });
      if (data?.accepted !== true) throw new Error('Login keep-alive change was not acknowledged');
      return data;
    },
  });
}

export interface DesktopReleaseStatus {
  current_version: string;
  latest_version: string | null;
  status: 'update_available' | 'up_to_date' | 'ahead' | 'unknown';
  stale: boolean;
  release_url: string | null;
  desktop_downloads?: Record<string, string> | null;
}

export function useCheckDesktopUpdates() {
  return useMutation({
    retry: false,
    networkMode: 'always',
    mutationFn: async () => {
      try {
        const result = await apiFetch<DesktopReleaseStatus>('/api/releases/latest?host=system&installation=unknown');
        if (typeof result?.current_version !== 'string') throw new Error('Invalid release response');
        return result;
      } catch (error) {
        if (error instanceof ApiHttpError && [404, 405].includes(error.status)) return null;
        throw error;
      }
    },
  });
}

export function desktopSettingsConflict(error: unknown) {
  if (!(error instanceof ApiHttpError) || error.status !== 409) return undefined;
  const { detail } = error;
  if (typeof detail === 'string') return detail;
  if (!detail || typeof detail !== 'object') return undefined;
  if ('message' in detail && typeof detail.message === 'string' && detail.message) return detail.message;
  if ('reason' in detail && typeof detail.reason === 'string') return detail.reason;
}

export { desktopSettingsConflict as desktopAdapterConflict };
