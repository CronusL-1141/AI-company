import { useQuery } from '@tanstack/react-query';
import { apiFetch } from './client';
import type { APIResponse } from '@/types';
import { accountReadOptions } from '@/lib/account-connection';
import type { PricingCatalogInUse } from './pricingPlanUsage';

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

/** Status for both providers. The account read reports the Codex catalog used for that account. */
export interface PricingAutoUpdate {
  last_attempt: PricingRefreshAttempt | null;
  last_success_at: string | null;
  /** Older servers report only Codex refresh attempts. */
  claude_last_attempt?: PricingRefreshAttempt | null;
  claude_last_success_at?: string | null;
  /** Deployment configuration and current catalogs. Older servers omit these fields. */
  configured?: boolean;
  codex_catalog?: PricingCatalogInUse | null;
  claude_catalog?: PricingCatalogInUse | null;
}

const PATH = '/api/pricing/auto-update';
// The account page's refresh action also re-reads the price status.
const AUTO_UPDATE_KEY = ['account-usage', 'pricing-auto-update'];

export function usePricingAutoUpdate() {
  return useQuery({
    ...accountReadOptions,
    queryKey: AUTO_UPDATE_KEY,
    queryFn: async () => (await apiFetch<APIResponse<PricingAutoUpdate>>(PATH)).data,
  });
}
