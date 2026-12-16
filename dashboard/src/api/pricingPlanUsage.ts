import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { apiFetch } from './client';
import type { APIResponse } from '@/types';
import type { PricingAccount, PricingVerificationSignal } from './accountUsage';
import { accountReadOptions } from '@/lib/account-connection';

/** Requests of a window priced at one price list, in use since ``in_use_from``. */
export interface PricingPlanCatalogUse {
  version: string;
  catalog_sha256: string;
  in_use_from: string;
  request_count: number;
}

/** One quota window of an account; an amount only when the local usage behind it is complete. */
export interface PricingPlanCapacityEstimate {
  account_key: string;
  limit_id: string;
  window_duration_ms: number;
  resets_at: string;
  observed_at: string;
  used_percent: number | null;
  status: 'estimated' | 'collecting' | 'unavailable' | 'expired';
  /** local_usage_incomplete: session logs still unread, or requests read but not priced yet (pending_*). */
  reason_code: 'bucket_activity_unattributed' | 'local_usage_incomplete' | 'local_usage_unavailable'
    | 'pricing_unavailable' | 'pricing_incomplete' | null;
  source: 'codex_local_logs';
  estimated_total_usd: string | null;
  delta_usd: string | null;
  delta_used_percent: number | null;
  interval_start: string | null;
  start_snapshot_id: string | null;
  end_snapshot_id: string;
  pending_file_count?: number | null;
  pending_bytes?: number | null;
  pending_request_count?: number | null;
  priced_request_count?: number | null;
  assumed_tier_request_count?: number | null;
  requested_tier_request_count?: number | null;
  /** Models of the interval that no price list so far prices. */
  unpriced_models?: string[];
  unpriced_request_count?: number | null;
  /** Usage of the interval that no one account can claim; not in delta_usd. */
  unattributed_request_count?: number | null;
  pricing_mode: 'standard_equivalent' | 'logged_tier' | 'launch_requested' | null;
  /** Oldest first; every priced request at the one in use when it was made. */
  price_catalogs?: PricingPlanCatalogUse[];
  price_verification?: PricingVerificationSignal[];
}

export interface PricingPlanAnchorReset {
  limit_id: 'codex';
  window_duration_ms: number;
}

export interface PricingPlanAnchor {
  account_key: string;
  limit_id: 'codex';
  window_duration_ms: number;
  snapshot_id: string;
  observed_at: string;
  used_percent: number;
  resets_at: string;
  reset_at: string;
  revision: number;
}

/** The catalog new requests are priced at; null when it could not be read. */
export interface PricingCatalogInUse {
  version: string;
  catalog_sha256: string;
  verified_at: string;
  /** Bundled with the OS, written by the automatic refresh (local), or configured by the deployment (env). */
  origin: 'env' | 'local' | 'bundled';
  /** Verified by a person, or fetched from LiteLLM's table and checked by no one. */
  verification: 'manual' | 'fetched';
  local_problem: 'invalid' | 'superseded' | null;
}

interface AccountPlanPricingDetail {
  account: PricingAccount;
  pricing_plan_estimates?: PricingPlanCapacityEstimate[];
  /** Absent on older servers. */
  price_catalog?: PricingCatalogInUse | null;
}

/** While usage is still being read or priced, ask again this often: each read also moves that on. */
const INCOMPLETE_REFETCH_MS = 10_000;

export function usePricingPlanCapacity(key: string) {
  return useQuery({
    ...accountReadOptions,
    queryKey: ['account-usage', key, 'plan'],
    enabled: Boolean(key),
    refetchInterval: (query) => query.state.data?.pricing_plan_estimates?.some(
      (estimate) => estimate.reason_code === 'local_usage_incomplete')
      ? INCOMPLETE_REFETCH_MS : accountReadOptions.refetchInterval(query),
    queryFn: async () => (await apiFetch<APIResponse<AccountPlanPricingDetail>>(
      '/api/account-usage/' + encodeURIComponent(key),
    )).data,
  });
}

export function useResetPricingPlanAnchor(key: string) {
  const client = useQueryClient();
  return useMutation({
    retry: false,
    mutationFn: async ({ limit_id, window_duration_ms }: PricingPlanAnchorReset) =>
      (await apiFetch<APIResponse<PricingPlanAnchor>>(
        '/api/account-usage/' + encodeURIComponent(key) + '/plan-anchor/reset',
        { method: 'POST', body: JSON.stringify({ limit_id, window_duration_ms }) },
      )).data,
    onSuccess: () => client.invalidateQueries({ queryKey: ['account-usage', key, 'plan'], exact: true }),
  });
}
