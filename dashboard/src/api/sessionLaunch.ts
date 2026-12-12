import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { apiFetch } from '@/api/client';
import type { APIListResponse, APIResponse } from '@/types';

export const launchStatuses = ['preparing', 'opened', 'arrived', 'manual', 'failed', 'unknown'] as const;
export type LaunchStatus = typeof launchStatuses[number];
export type LaunchHost = 'codex' | 'claude_code';
export type LaunchWhere = 'auto' | 'orca' | 'terminal';
export type LaunchMethod = Exclude<LaunchWhere, 'auto'> | 'manual';

interface LaunchRequest {
  host: LaunchHost;
  cwd: string;
  prompt: string;
  where: LaunchWhere;
  focus: boolean;
  task_id?: string;
  model?: string;
  account_dir?: string;
}

export interface SessionLaunch {
  id: string;
  host: LaunchHost;
  cwd: string;
  project_id: string;
  prompt: string;
  actual_where: LaunchMethod | null;
  task_id: string;
  source: 'claude' | 'codex' | 'local';
  source_name: string;
  session_id: string | null;
  status: LaunchStatus;
  reason: string;
  created_at: string;
}

export interface SessionLaunchDetail extends SessionLaunch {
  manual_command: string;
  notice: string;
}

export interface SessionLaunchSettings {
  agent_enabled: boolean;
  available: boolean;
  reason: string;
  methods: Record<LaunchMethod, string | null>;
  counts_24h: Partial<Record<LaunchStatus, number>>;
}

const settingsPath = '/api/settings/session-launch';
const launchPath = '/api/session-launches';
const settingsKey = ['settings', 'session-launch'] as const;
const historyKey = ['session-launches'] as const;

export function useSessionLaunchSettings() {
  return useQuery({
    queryKey: settingsKey,
    queryFn: async ({ signal }) => (await apiFetch<APIResponse<SessionLaunchSettings>>(settingsPath, { signal })).data,
  });
}

export function useSetSessionLaunchSettings() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async (agentEnabled: boolean) => (await apiFetch<APIResponse<SessionLaunchSettings>>(settingsPath, {
      method: 'PUT',
      body: JSON.stringify({ agent_enabled: agentEnabled }),
    })).data,
    onMutate: () => client.cancelQueries({ queryKey: settingsKey }),
    onSuccess: async (settings) => {
      await client.cancelQueries({ queryKey: settingsKey });
      client.setQueryData(settingsKey, settings);
    },
  });
}

export function useCreateSessionLaunch() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async (request: LaunchRequest) => (await apiFetch<APIResponse<SessionLaunchDetail>>(launchPath, {
      method: 'POST',
      body: JSON.stringify(request),
    })).data,
    retry: false,
    onSettled: () => {
      void client.invalidateQueries({ queryKey: settingsKey });
      void client.invalidateQueries({ queryKey: historyKey });
    },
  });
}

export function useSessionLaunchHistory(status: LaunchStatus | '') {
  const filter = status ? `?${new URLSearchParams({ status })}` : '';
  return useQuery({
    queryKey: [...historyKey, 'list', status],
    queryFn: async ({ signal }) => (await apiFetch<APIListResponse<SessionLaunch>>(`${launchPath}${filter}`, { signal })).data,
  });
}

export function useSessionLaunchDetail(id: string) {
  return useQuery({
    queryKey: [...historyKey, 'detail', id],
    queryFn: async ({ signal }) => (
      await apiFetch<APIResponse<SessionLaunchDetail>>(`${launchPath}/${encodeURIComponent(id)}`, { signal })
    ).data,
  });
}
