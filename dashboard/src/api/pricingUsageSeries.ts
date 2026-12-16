import { apiFetch } from './client';
import type { APIResponse } from '@/types';

// What usage over time costs at API prices: GET /api/pricing/usage-series
// (aiteam.types.PricingUsageSeries). Apart from the usage itself, and read with the same
// query: its steps and group keys are the usage series'. Amounts are decimal strings
// (lib/usd.ts adds them up) and null, never 0, where no request has one.

export interface PricingUsageSeriesValue {
  amount_usd: string | null;
  priced_requests: number;
  unpriced_requests: number;
  assumed_tier_requests: number;
}

export interface PricingUsageSeriesBucket {
  start: string;
  values: Record<string, PricingUsageSeriesValue>;
  /** Requests without an amount, by `PricingUnpricedUsage.key`, whatever the split. */
  unpriced: Record<string, number>;
}

/** A host's model with requests that have no amount, over the whole series. */
export interface PricingUnpricedUsage {
  key: string;
  harness: string;
  model: string | null;
  requests: number;
}

/** The first price list a machine noted: what it used before is priced at it. `in_use_from` is its local moment. */
export interface PricingFirstCatalog {
  origin: string;
  version: string;
  in_use_from: string;
}

export interface PricingUsageSeries {
  basis: 'api_equivalent';
  currency: 'USD';
  buckets: PricingUsageSeriesBucket[];
  /** The most requests first. */
  unpriced: PricingUnpricedUsage[];
  /** Hosts with usage here and not one amount anywhere. */
  unpriced_hosts: string[];
  /** Requests still being priced: their amounts are yet to come. */
  pending_requests: number;
  /** The price list in use on the service's machine; null where none of the amounts was settled there. */
  catalog_version: string | null;
  /** Only where some of these amounts are from before it. */
  first_catalogs: PricingFirstCatalog[];
}

/** The amounts of the usage series this query asks for. */
export async function readAmounts(query: URLSearchParams): Promise<PricingUsageSeries> {
  return (await apiFetch<APIResponse<PricingUsageSeries>>(`/api/pricing/usage-series?${query}`)).data;
}
