import { useMemo } from 'react';
import {
  useUsageOverview,
  type SeriesAnswer, type SeriesScope, type SeriesSplit, type SeriesStep, type UsageAnswer,
} from '@/api/usageSeries';
import { daysOf, isWithin, stepUnit, type DayRange, type StepUnit, type UsageRange } from '@/lib/usageRange';

/** What the page shows of a range, every part of it out of the one answer. */
export interface RangeUsage extends Pick<UsageAnswer, 'scope' | 'range' | 'recorded'> {
  days: DayRange;
  unit: StepUnit;
  /** The year its heatmap always shows, split as the page is. */
  year: SeriesAnswer;
  /** The range, split the same way: what its numbers add up and its trend is drawn from. */
  counted: SeriesAnswer;
  /** The range by project, every one apart. */
  projects: SeriesAnswer;
  /** The steps that tell a lack of use from a lack of metering. */
  evidence: SeriesStep[];
}

/** An hour does not say that a session of its day went unmetered. The day does, where the year reaches back to it. */
function evidenceOf({ range, usage }: UsageAnswer, days: DayRange): SeriesStep[] {
  const { grain, buckets } = usage.range.model;
  if (grain === 'day') return buckets;
  const byDay = usage.year.model.buckets.filter(({ start }) => isWithin(start, days));
  return range === '24h' || byDay.length === 0 ? [...buckets, ...byDay] : byDay;
}

function rangeUsage(answer: UsageAnswer, split: SeriesSplit): RangeUsage {
  const { scope, range, recorded, usage, amounts } = answer;
  const days = { first: usage.range.first_day, last: usage.range.last_day };
  return {
    scope, range, recorded, days,
    unit: stepUnit(range, days),
    year: { usage: usage.year[split], amounts: amounts.year[split] },
    counted: { usage: usage.range[split], amounts: amounts.range[split] },
    projects: { usage: usage.range.each_project, amounts: amounts.range.each_project },
    evidence: evidenceOf(answer, days),
  };
}

/** The usage of a range. While it is on its way the one before it stands in (`pending`), but never another scope's. */
export function useRangeUsage(asked: UsageRange, split: SeriesSplit, scope: SeriesScope) {
  const { data: answer, isPlaceholderData: pending, error } = useUsageOverview(asked, scope);
  const usage = useMemo(() => (answer ? rangeUsage(answer, split) : null), [answer, split]);
  const settled = usage !== null && !pending;
  return {
    usage, pending, error,
    /** The range chosen and its days, which the bar and the heatmap have before its usage comes. */
    range: settled ? usage.range : asked,
    days: settled ? usage.days : usage && daysOf(asked, usage.recorded),
  };
}
