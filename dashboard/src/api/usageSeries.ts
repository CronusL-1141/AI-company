import { useQuery } from '@tanstack/react-query';
import { apiFetch } from './client';
import { readAmounts } from './pricingUsageSeries';
import type { APIResponse } from '@/types';

// Usage over time: GET /api/usage/series (aiteam.types.UsageSeries). The four layers
// stay apart and nothing sums them; how complete a number is comes with it, as the
// step's `state` and the series' `coverage`. Dates and hours are the service's local
// ones: shown as they are, never converted.

export type SeriesSplit = 'model' | 'project' | 'node';

/** One group's usage in one step; a layer nobody measured is null, not 0. */
export interface StepValue {
  input_tokens: number | null;
  output_tokens: number | null;
  cache_creation_tokens: number | null;
  cache_read_tokens: number | null;
  requests: number;
}

export type LayerKey = Exclude<keyof StepValue, 'requests'>;

export const LAYER_KEYS: readonly LayerKey[] = [
  'output_tokens', 'input_tokens', 'cache_creation_tokens', 'cache_read_tokens',
];

export interface SeriesGroup {
  key: string;
  label: string | null;
  harness: string | null;
  /** Place in the palette, 1 to 7; null for the groups that name nothing single. */
  color: number | null;
  /** What was folded into this group (only `other` has any). */
  members: (Pick<SeriesGroup, 'key' | 'label' | 'harness'> & { requests: number })[];
}

export type StepState = 'measured' | 'partial' | 'unmeasured' | 'no_record';

export interface SeriesStep {
  /** `YYYY-MM-DD`, or the hour as ISO 8601 with the service's offset. */
  start: string;
  state: StepState;
  /** Whether the values are all there was. */
  complete: boolean;
  active: boolean;
  values: Record<string, StepValue>;
  /** Host -> sessions and dispatches whose usage was not metered by the hour. */
  unmeasured: Record<string, number>;
}

export interface HostMetering {
  measured_from: string;
  complete_from: string;
  backfilled_until: string | null;
}

export interface UsageSeries {
  group_by: SeriesSplit;
  utc_offset_minutes: number;
  groups: SeriesGroup[];
  buckets: SeriesStep[];
  coverage: Record<string, HostMetering>;
  recorded_from: string | null;
  last_used_at: string | null;
  generated_at: string;
}

/** The groups without a palette place, and the project filter for usage without a project. */
export const OTHER_GROUP = 'other';
export const UNASSIGNED = 'unassigned';

/** Whose usage: a project id, `unassigned` or '' for all; a machine ('' names the unrecorded) or null for all. */
export interface SeriesScope {
  project: string;
  node: string | null;
}

const SERIES_KEY = ['usage', 'series'];

/** Every series the page has read, for a refresh. */
export const seriesQueries = { queryKey: SERIES_KEY };

/** Usage over time, with what it costs: read together, so that the two always have the same steps and groups. */
export function useUsageSeries(grain: 'day' | 'hour', span: number, split: SeriesSplit, scope: SeriesScope) {
  return useQuery({
    queryKey: [...SERIES_KEY, scope.project, scope.node, grain, span, split],
    queryFn: async () => {
      const query = new URLSearchParams({ grain, span: String(span), group_by: split, project_id: scope.project });
      if (scope.node !== null) query.set('origin', scope.node);
      const [usage, amounts] = await Promise.all([
        apiFetch<APIResponse<UsageSeries>>(`/api/usage/series?${query}`), readAmounts(query),
      ]);
      return { usage: usage.data, amounts };
    },
    // Another split of the same usage replaces the charts in place; another scope's never stand in.
    placeholderData: (previous, query) =>
      query?.queryKey[2] === scope.project && query.queryKey[3] === scope.node ? previous : undefined,
  });
}

/** Several groups' usage together, layer by layer; null when there is none. */
export function addValues(values: StepValue[]): StepValue | null {
  if (values.length === 0) return null;
  const sum = { ...values[0] };
  for (const value of values.slice(1)) {
    for (const layer of LAYER_KEYS) {
      const added = value[layer];
      if (added !== null) sum[layer] = (sum[layer] ?? 0) + added;
    }
    sum.requests += value.requests;
  }
  return sum;
}
