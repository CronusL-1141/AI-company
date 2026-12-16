import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { apiFetch } from './client';
import { accountReadOptions } from '@/lib/account-connection';
import { monitorSavedNewData } from '@/lib/account-usage';
import type { APIResponse } from '@/types';

export interface PricingAccount {
  account_key: string;
  label: string;
  created_at: string;
}

interface PricingAccountsData {
  accounts: PricingAccount[];
  current_account_key: string | null;
}

export interface PricingVerificationSignal {
  model: string;
  canonical_model: string | null;
  status: 'fresh' | 'stale' | 'unverified' | 'unpriced';
  verified_at: string | null;
  /** Fetched when a rate used came from LiteLLM's table unreviewed; null without a rate; absent on older servers. */
  verification?: 'manual' | 'fetched' | null;
  missing_price: boolean;
}

interface CapturedAccount {
  account: PricingAccount;
}

export interface PricingMonitorSettings {
  enabled: boolean;
  interval_ms: number;
}

export interface PricingMonitorState {
  account_key: string;
  settings: PricingMonitorSettings;
  revision: number;
  status: 'disabled' | 'waiting' | 'sampling' | 'error' | 'paused_account_changed';
  runtime_running: boolean;
  last_started_at: string | null;
  last_finished_at: string | null;
  next_run_at: string | null;
  last_error: string | null;
  /** A due round skipped because local Codex had no new activity. */
  last_skipped_at?: string | null;
}

const ROOT = '/api/account-usage';
const accountPath = (key: string) => `${ROOT}/${encodeURIComponent(key)}`;

export function usePricingAccounts() {
  return useQuery({
    ...accountReadOptions,
    queryKey: ['account-usage'],
    // The account list only changes on a capture or a login switch; captures
    // invalidate it directly, so a slow poll only catches the latter.
    refetchInterval: 60_000,
    queryFn: async () => (await apiFetch<APIResponse<PricingAccountsData>>(ROOT)).data,
  });
}

export function useCapturePricingAccount() {
  const client = useQueryClient();
  return useMutation({
    retry: false,
    mutationFn: async () => (await apiFetch<APIResponse<CapturedAccount>>(
      `${ROOT}/capture`, { method: 'POST', body: '{}' },
    )).data,
    onSuccess: ({ account }) => {
      // Capture confirms the current login, but is not a manual history pin.
      // Publish it immediately even if the subsequent list refresh disconnects.
      client.setQueryData<PricingAccountsData>(['account-usage'], (previous) => ({
        accounts: previous?.accounts.some((item) => item.account_key === account.account_key)
          ? previous.accounts.map((item) => item.account_key === account.account_key ? account : item)
          : [...(previous?.accounts ?? []), account],
        current_account_key: account.account_key,
      }));
      void client.invalidateQueries({ queryKey: ['account-usage'] });
    },
  });
}

export function useLabelPricingAccount() {
  const client = useQueryClient();
  return useMutation({
    retry: false,
    mutationFn: async ({ key, label }: { key: string; label: string }) => (
      await apiFetch<APIResponse<PricingAccount>>(`${accountPath(key)}/label`, {
        method: 'PATCH', body: JSON.stringify({ label }),
      })
    ).data,
    onSuccess: () => { void client.invalidateQueries({ queryKey: ['account-usage'] }); },
  });
}

export function usePricingMonitor(key: string) {
  const client = useQueryClient();
  return useQuery({
    ...accountReadOptions,
    queryKey: ['account-usage', key, 'monitor'],
    enabled: Boolean(key),
    refetchInterval: 10_000,
    queryFn: async () => {
      const previous = client.getQueryData<PricingMonitorState>(['account-usage', key, 'monitor']);
      const result = (await apiFetch<APIResponse<PricingMonitorState>>(`${accountPath(key)}/monitor`)).data;
      if (monitorSavedNewData(previous, result)) {
        void client.invalidateQueries({ queryKey: ['account-usage', key, 'plan'], exact: true });
      }
      return result;
    },
  });
}

export function useUpdatePricingMonitor() {
  const client = useQueryClient();
  return useMutation({
    retry: false,
    mutationFn: async ({ key, settings }: {
      key: string;
      settings: { enabled: true; interval_ms: number } | { enabled: false; interval_ms?: number };
    }) => (
      await apiFetch<APIResponse<PricingMonitorState>>(`${accountPath(key)}/monitor`, {
        method: 'PUT', body: JSON.stringify(settings),
      })
    ).data,
    onSuccess: (result, { key }) => {
      const previous = client.getQueryData<PricingMonitorState>(['account-usage', key, 'monitor']);
      if (monitorSavedNewData(previous, result)) {
        void client.invalidateQueries({ queryKey: ['account-usage', key, 'plan'], exact: true });
      }
      client.setQueryData(['account-usage', key, 'monitor'], result);
      void client.invalidateQueries({ queryKey: ['account-usage', key, 'monitor'], exact: true });
    },
  });
}
