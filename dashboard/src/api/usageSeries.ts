import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { ApiHttpError, apiFetch } from './client';
import { readAmounts, readOverviewAmounts } from './pricingUsageSeries';
import { DEFAULT_RANGE, settledRange, writeRange, type RecordedDays, type UsageRange } from '@/lib/usageRange';
import type { APIResponse } from '@/types';

// Usage over time: one series (GET /api/usage/series, aiteam.types.UsageSeries), or all those of the
// usage page out of one reading (GET /api/usage/overview, aiteam.types.UsageOverview), the fields the
// pages read. The four layers stay apart and nothing sums them. Dates and hours are the service's
// local ones: shown as they are, never converted.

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

/** `upcoming`: an hour of today that is still to come. */
export type StepState = 'measured' | 'partial' | 'unmeasured' | 'no_record' | 'upcoming';

export interface SeriesStep {
  /** `YYYY-MM-DD`, or the hour as ISO 8601 with the service's offset. */
  start: string;
  /** Only a `measured` step without values had no usage. */
  state: StepState;
  active: boolean;
  values: Record<string, StepValue>;
}

export interface UsageSeries {
  grain: 'day' | 'hour';
  group_by: SeriesSplit;
  groups: SeriesGroup[];
  buckets: SeriesStep[];
  /** Every host with usage on record, whatever the project or host asked for. */
  coverage: Record<string, unknown>;
  /** The day of the first record there is, whatever was asked for. */
  recorded_from: string | null;
  last_used_at: string | null;
}

/** A series and what it costs: the steps and groups of the two are the same. */
export interface SeriesAnswer {
  usage: UsageSeries;
  amounts: Awaited<ReturnType<typeof readAmounts>>;
}

/** Consecutive days, a series for each way their usage is split. */
interface OverviewDays<Series> extends Record<SeriesSplit, Series> {
  first_day: string;
  last_day: string;
}

/** One screen of the usage page. The same time adds up to the same in every series of it. */
export interface Overview<Series> {
  /** The last year by day, up to the service's today. */
  year: OverviewDays<Series>;
  /** The range by day, or by hour where that is one day or the last 24 hours; `each_project` folds none of them. */
  range: OverviewDays<Series> & { each_project: Series };
}

/** What the usage page shows, all of it: the two answers to one question, and what the question was. */
export interface UsageAnswer {
  scope: SeriesScope;
  range: UsageRange;
  recorded: RecordedDays;
  usage: Overview<UsageSeries>;
  amounts: Awaited<ReturnType<typeof readOverviewAmounts>>;
}

/** Which steps: the last so many up to now. */
export interface SeriesSteps {
  grain: UsageSeries['grain'];
  span: number;
}

/** The days of the last year, today the last of them. */
export const YEAR_BY_DAY: SeriesSteps = { grain: 'day', span: 365 };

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
const OVERVIEW_KEY = ['usage', 'overview'];

/** Every single series that was read, and every answer of the usage page, for a refresh. */
export const seriesQueries = { queryKey: SERIES_KEY };
export const overviewQueries = { queryKey: OVERVIEW_KEY };

/**
 * Read anew whenever a page opens and on its refresh button. Staying there reads nothing, however long:
 * not on coming back to the window or online, nor on going back to something already read.
 */
export const readOnOpen = {
  staleTime: Infinity, refetchOnMount: 'always', refetchOnWindowFocus: false, refetchOnReconnect: false,
} as const;

/** What is asked of whose usage, as every route takes it. */
function queryOf(asked: Record<string, string>, { project, harness }: SeriesScope): URLSearchParams {
  return new URLSearchParams({ ...asked, project_id: project, ...(harness && { harness }) });
}

/** One series, with what it costs: read together, so that the two always have the same steps and groups. */
export function useUsageSeries({ grain, span }: SeriesSteps, split: SeriesSplit, scope: SeriesScope) {
  const asked = String(queryOf({ grain, span: String(span) }, scope));
  return useQuery({
    ...readOnOpen,
    queryKey: [...SERIES_KEY, asked, split],
    queryFn: async (): Promise<SeriesAnswer> => {
      const query = new URLSearchParams(asked);
      query.set('group_by', split);
      const [usage, amounts] = await Promise.all([
        apiFetch<APIResponse<UsageSeries>>(`/api/usage/series?${query}`), readAmounts(query),
      ]);
      return { usage: usage.data, amounts };
    },
  });
}

/** The days there are to pick: none while no usage was ever metered, whatever else is on record since when. */
function recordedDays({ year: { model, last_day } }: Overview<UsageSeries>): RecordedDays {
  return { first: Object.keys(model.coverage).length > 0 ? model.recorded_from : null, today: last_day };
}

async function readOverview(range: UsageRange, scope: SeriesScope): Promise<UsageAnswer> {
  const query = queryOf(typeof range === 'string' ? { range } : { first_day: range.first, last_day: range.last }, scope);
  const [{ data: usage }, amounts] = await Promise.all([
    apiFetch<APIResponse<Overview<UsageSeries>>>(`/api/usage/overview?${query}`), readOverviewAmounts(query),
  ]);
  return { scope, range, recorded: recordedDays(usage), usage, amounts };
}

/**
 * The same of a range from an address, which may be an old one or mistyped: of its days those on record,
 * and the default range where there are none or the service refuses them, as it does days to come.
 */
async function readShowable(asked: UsageRange, scope: SeriesScope): Promise<UsageAnswer> {
  let range: UsageRange = DEFAULT_RANGE;
  try {
    const answer = await readOverview(asked, scope);
    range = settledRange(asked, answer.recorded);
    if (writeRange(range) === writeRange(asked)) return answer;
  } catch (error) {
    if (!(error instanceof ApiHttpError && error.status === 400)) throw error;
  }
  return readOverview(range, scope);
}

/**
 * One answer for all the usage page shows of a range. Until it has come, the one before stands in for it
 * (`isPlaceholderData`), unless that is of another scope. What was read serves for as long as the page is
 * open, and never the page opened after it.
 */
export function useUsageOverview(range: UsageRange, scope: SeriesScope) {
  const [visit] = useState(Math.random);
  return useQuery({
    ...readOnOpen,
    queryKey: [...OVERVIEW_KEY, visit, scope.project, scope.harness, writeRange(range)],
    queryFn: () => readShowable(range, scope),
    placeholderData: (before) => (
      before?.scope.project === scope.project && before.scope.harness === scope.harness ? before : undefined),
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
