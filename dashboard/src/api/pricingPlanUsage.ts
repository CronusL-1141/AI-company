import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { apiFetch } from './client';
import type { APIResponse } from '@/types';
import type { PlanCapacityEstimate } from './planUsage';
import type { PricingVerificationSignal } from './accountUsage';
import { accountReadOptions } from '@/lib/account-connection';

export interface PricingPlanCapacityEstimate {
  /** Rates involved in the latest local sample only; absent on older servers. */
  price_verification?: PricingVerificationSignal[];
  account_key: string;
  limit_id: string;
  window_duration_ms: number;
  resets_at: string;
  observed_at: string;
  used_percent: number | null;
  estimated_total_usd: string | null;
  assumed_tier_request_count?: number | null;
  requested_tier_request_count?: number | null;
  priced_request_count?: number | null;
  /** Cycle models the price catalog cannot price; absent on older servers. */
  unpriced_models?: string[];
  unpriced_request_count?: number | null;
  /** Never-priced cycle requests priced at the current catalog, already in delta_usd; absent on older servers. */
  repriced_request_count?: number | null;
  repriced_usd?: string | null;
  repricing_catalog_version?: string | null;
  repricing_catalog_sha256?: string | null;
  prediction_basis?: 'cycle_anchor_missing_zero' | null;
  last_estimated_total_usd?: string | null;
  last_estimate_observed_at?: string | null;
  delta_usd: string | null;
  delta_used_percent: number | null;
  start_snapshot_id: string | null;
  end_snapshot_id: string;
  interval_start: string | null;
  status: 'estimated' | 'collecting' | 'unavailable' | 'expired';
  source: 'codex_local_logs';
  pricing_mode: 'standard_equivalent' | 'logged_tier' | 'launch_requested' | null;
  catalog_version: string | null;
  catalog_sha256: string | null;
  reason_code: 'local_usage_unavailable' | 'bucket_activity_unattributed' | 'pricing_unavailable' | 'pricing_incomplete' | null;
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

/** The catalog the account read priced with; null when it could not be read. */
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
  pricing_plan_estimates?: PricingPlanCapacityEstimate[];
  plan_estimates?: PlanCapacityEstimate[];
  /** Absent on older servers. */
  price_catalog?: PricingCatalogInUse | null;
}

export function usePricingPlanCapacity(key: string) {
  return useQuery({
    ...accountReadOptions,
    queryKey: ['account-usage', key, 'plan'],
    enabled: Boolean(key),
    queryFn: async () => (await apiFetch<APIResponse<AccountPlanPricingDetail>>(
      '/api/account-usage/' + encodeURIComponent(key) + '?include_pricing=false',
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
