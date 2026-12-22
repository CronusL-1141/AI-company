import type { SeriesStep } from '@/api/usageSeries';
import type { Translations } from '@/i18n';
import { calendarLayout } from '@/lib/usageChart';
import type { CalendarNames } from './calendarNames';
import type { Measure } from './measures';
import { daysText } from './rangeText';
import { stepsColumn, type ShownGroup } from './seriesView';
import type { ChartColumn } from './StackedColumns';
import type { RangeUsage } from './useRangeUsage';

/** Days parted as the heatmap has them, a week to a column, Sunday first: the ends may be shorter. */
function weeksOf(days: SeriesStep[]): SeriesStep[][] {
  const { places } = calendarLayout(days.map(({ start }) => start));
  return days.reduce<SeriesStep[][]>((weeks, day, index) => {
    const { column } = places[index];
    (weeks[column] ??= []).push(day);
    return weeks;
  }, []);
}

/** The columns of the trend: the hours, the days or the weeks of a range, the one that is not over marked as under way. */
export function trendColumns({ counted, unit, days, recorded }: RangeUsage, groups: ShownGroup[], measure: Measure, options: {
  only: string | null; t: Translations; names: CalendarNames;
}): ChartColumn[] {
  const { t, names, only } = options;
  const steps = counted.usage.buckets;
  const parts = unit === 'week' ? weeksOf(steps) : steps.map((step) => [step]);
  // Today has its hours to come already: the one under way is before them.
  const begun = parts.filter(([{ state }]) => state !== 'upcoming').length;
  return parts.map((part, index) => {
    const [first, last] = [part[0].start, part[part.length - 1].start];
    return stepsColumn(part, groups, measure, {
      label: unit === 'hour' ? first.slice(11, 13) : first.slice(5),
      title: unit === 'hour' ? `${first.slice(5, 10)} ${first.slice(11, 16)}` : daysText({ first, last }, t, names),
      only, soFar: days.last === recorded.today && index === begun - 1, t,
    });
  });
}
