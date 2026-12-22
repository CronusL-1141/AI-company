import type { SeriesStep } from '@/api/usageSeries';
import type { Translations } from '@/i18n';
import { calendarLayout } from '@/lib/usageChart';
import type { CalendarNames } from './calendarNames';
import type { Measure } from './measures';
import { daysText } from './rangeText';
import { stepsColumn, type ShownGroup } from './seriesView';
import type { ChartColumn } from './StackedColumns';
import type { RangeUsage } from './useRangeUsage';

const HOURS = 24;

/** The hour of a step, two digits. */
const hourOf = ({ start }: SeriesStep) => start.slice(11, 13);

/** Days parted as the heatmap has them, a week to a column, Sunday first: the ends may be shorter. */
function weeksOf(days: SeriesStep[]): SeriesStep[][] {
  const { places } = calendarLayout(days.map(({ start }) => start));
  return days.reduce<SeriesStep[][]>((weeks, day, index) => {
    const { column } = places[index];
    (weeks[column] ??= []).push(day);
    return weeks;
  }, []);
}

/** The rest of a day that is not over, so that it is as wide as any other. */
function hoursAhead(hours: SeriesStep[], day: string, text: Translations['usageOverview']): ChartColumn[] {
  const next = hours.length > 0 ? Number(hourOf(hours[hours.length - 1])) + 1 : 0;
  return Array.from({ length: HOURS - next }, (_, index) => {
    const hour = String(next + index).padStart(2, '0');
    return {
      key: `${day}T${hour}`, label: hour, parts: [], remarks: [text.stepAhead],
      tip: { title: `${day.slice(5)} ${hour}:00`, rows: [], notes: [text.stepAhead] },
    };
  });
}

/** The columns of the trend: the hours, the days or the weeks of a range, today marked as under way. */
export function trendColumns({ drawn: { steps }, unit, range, days, recorded: { today } }: RangeUsage, groups: ShownGroup[], measure: Measure, options: {
  only: string | null; t: Translations; names: CalendarNames;
}): ChartColumn[] {
  const { t, names, only } = options;
  const toDate = days.last >= today;
  const parts = unit === 'week' ? weeksOf(steps) : steps.map((step) => [step]);
  const columns = parts.map((part, index) => {
    const [first, last] = [part[0].start, part[part.length - 1].start];
    return stepsColumn(part, groups, measure, {
      label: unit === 'hour' ? hourOf(part[0]) : first.slice(5),
      title: unit === 'hour' ? `${first.slice(5, 10)} ${first.slice(11, 16)}` : daysText({ first, last }, t, names),
      only, soFar: toDate && index === parts.length - 1, t,
    });
  });
  // One day is drawn whole; the last twenty-four hours end now.
  return unit === 'hour' && range !== '24h' && toDate ? [...columns, ...hoursAhead(steps, days.last, t.usageOverview)] : columns;
}
