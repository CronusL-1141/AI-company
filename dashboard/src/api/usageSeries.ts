import { useQuery } from '@tanstack/react-query';
import { apiFetch } from './client';
import { readAmounts } from './pricingUsageSeries';
import type { DayRange } from '@/lib/usageRange';
import type { APIResponse } from '@/types';

// Usage over time: GET /api/usage/series (aiteam.types.UsageSeries), the fields the page
// reads. The four layers stay apart and nothing sums them. Dates and hours are the
// service's local ones: shown as they are, never converted.

export type SeriesSplit = 'model' | 'project';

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
  /** Only a `measured` step without values had no usage. */
  state: StepState;
  active: boolean;
  values: Record<string, StepValue>;
}

export interface UsageSeries {
  group_by: SeriesSplit;
  groups: SeriesGroup[];
  buckets: SeriesStep[];
  /** Every host with usage on record, whatever the project or host asked for. */
  coverage: Record<string, unknown>;
  /** The day of the first record there is, whatever was asked for. */
  recorded_from: string | null;
  last_used_at: string | null;
}

/** Which steps: the last so many up to now, or every one of some days. */
export interface SeriesSteps {
  grain: 'day' | 'hour';
  span: number | DayRange;
}

/** The days of the last year, today the last of them. */
export const YEAR_BY_DAY: SeriesSteps = { grain: 'day', span: 365 };
export const DAY_BY_HOUR: SeriesSteps = { grain: 'hour', span: 24 };

/** The groups without a palette place, and the project filter for usage without a project. */
export const OTHER_GROUP = 'other';
export const UNASSIGNED = 'unassigned';

/**
 * Whose usage: a project id, `unassigned` or '' for all; a host or '' for all. Every machine's usage
 * and every imported computer's count together: no view of usage narrows it to one.
 */
export interface SeriesScope {
  project: string;
  harness: string;
}

const SERIES_KEY = ['usage', 'series'];

/** Every series the page has read, for a refresh. */
export const seriesQueries = { queryKey: SERIES_KEY };

/**
 * Read anew whenever a page opens and on its refresh button. Staying there reads nothing, however long:
 * not on coming back to the window or online, nor on going back to something already read.
 */
export const readOnOpen = {
  staleTime: Infinity, refetchOnMount: 'always', refetchOnWindowFocus: false, refetchOnReconnect: false,
} as const;

/** The steps and the scope as both routes take them. */
function stepsQuery({ grain, span }: SeriesSteps, { project, harness }: SeriesScope): string {
  const query = new URLSearchParams({ grain });
  if (typeof span === 'number') {
    query.set('span', String(span));
  } else {
    query.set('first_day', span.first);
    query.set('last_day', span.last);
  }
  query.set('project_id', project);
  if (harness) query.set('harness', harness);
  return query.toString();
}

/**
 * Usage over time, with what it costs: read together, so that the two always have the same steps and
 * groups. Unless `fold` is off, the groups without a colour are one (`other`), without a number each.
 */
export function useUsageSeries(
  steps: SeriesSteps, split: SeriesSplit, scope: SeriesScope,
  { fold = true, enabled = true }: { fold?: boolean; enabled?: boolean } = {},
) {
  const asked = stepsQuery(steps, scope);
  return useQuery({
    ...readOnOpen,
    enabled,
    queryKey: [...SERIES_KEY, asked, split, fold],
    queryFn: async () => {
      const query = new URLSearchParams(asked);
      query.set('group_by', split);
      if (!fold) query.set('fold', 'false');
      const [usage, amounts] = await Promise.all([
        apiFetch<APIResponse<UsageSeries>>(`/api/usage/series?${query}`), readAmounts(query),
      ]);
      return { usage: usage.data, amounts };
    },
  });
}

/** The hosts with usage on record, in everything the service has: asked apart from the charts, so a choice never narrows it. */
export function useUsageHarnesses() {
  return useQuery({
    ...readOnOpen,
    queryKey: [...SERIES_KEY, 'harnesses'],
    queryFn: async () => Object.keys(
      (await apiFetch<APIResponse<UsageSeries>>('/api/usage/series?grain=hour&span=24&group_by=none')).data.coverage),
  });
}

/** One answer of {@link useUsageSeries}: the usage and what it costs, step by step the same. */
export type SeriesAnswer = NonNullable<ReturnType<typeof useUsageSeries>['data']>;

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
