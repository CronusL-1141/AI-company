import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { apiFetch } from './client';
import type { APIResponse } from '@/types';
import { accountReadOptions } from '@/lib/account-connection';

/** Why an automatic catalog refresh failed; the server never sends exception text. */
export type CatalogRefreshError = 'timeout' | 'proxy' | 'connect' | 'http_status' | 'http' | 'too_large'
  | 'structure' | 'rate_jump' | 'rate_order' | 'write' | 'child' | 'other';

/** Why a refresh left a model of the table out (its built-in prices stay). */
export type CatalogSkipReason = 'other_threshold' | 'contradictory_bands';

/** One refresh: when it started and how it ended, together. No outcome yet: under way, or cut off. */
export interface PricingRefreshAttempt {
  started_at: string;
  outcome: 'updated' | 'unchanged' | 'failed' | null;
  error: CatalogRefreshError | null;
  /** The model a failed check named; a model name only, never other text of the table. */
  error_model: string | null;
  /** The HTTP status of an http_status failure, as a label such as "404". */
  error_status: string | null;
  /** The models the attempt left out, counted by reason. */
  skipped: Partial<Record<CatalogSkipReason, number>>;
}

/** The switch and the last attempt; the catalog in use comes with the account read (price_catalog). */
export interface PricingAutoUpdate {
  enabled: boolean;
  last_attempt: PricingRefreshAttempt | null;
  last_success_at: string | null;
}

const PATH = '/api/pricing/auto-update';
// Under the account page's key: its refresh button re-reads the switch as well.
const AUTO_UPDATE_KEY = ['account-usage', 'pricing-auto-update'];

export function usePricingAutoUpdate() {
  return useQuery({
    ...accountReadOptions,
    queryKey: AUTO_UPDATE_KEY,
    queryFn: async () => (await apiFetch<APIResponse<PricingAutoUpdate>>(PATH)).data,
  });
}

export function useSetPricingAutoUpdate() {
  const client = useQueryClient();
  return useMutation({
    retry: false,
    mutationFn: async (enabled: boolean) => (await apiFetch<APIResponse<PricingAutoUpdate>>(
      PATH, { method: 'PUT', body: JSON.stringify({ enabled }) },
    )).data,
    onSuccess: (state: PricingAutoUpdate) => { client.setQueryData(AUTO_UPDATE_KEY, state); },
  });
}
