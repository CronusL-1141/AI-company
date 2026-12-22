import { useMemo } from 'react';
import type { SeriesStep, UsageSeries } from '@/api/usageSeries';
import { useLang, useT } from '@/i18n';
import { quartiles, shadeOf } from '@/lib/usageChart';
import { isWithin, type DayRange, type RecordedDays, type UsageRange } from '@/lib/usageRange';
import { calendarNames } from './calendarNames';
import { CalendarHeatmap, shadeColor } from './CalendarHeatmap';
import { ChartCard } from './ChartCard';
import type { Measure } from './measures';
import { countedDaysText } from './rangeText';
import { daysTip, type ShownGroup } from './seriesView';
import { summaryMeasures } from './SummaryTiles';

const SHADES = [0, 1, 2, 3, 4];

/** The range a page counts, and what picking days on the heatmap does to it. */
export interface DayChoice {
  range: UsageRange;
  days: DayRange;
  recorded: RecordedDays;
  onPick: (days: DayRange) => void;
}

/**
 * The year, a cell a day, whatever range the page counts. The shades are quarters of the days shown, so
 * they move with the measure and the group. With a `choice` the days outside its range fade, and days are picked here.
 */
export function YearCard({ series, measure, amounts, only, choice }: {
  series: UsageSeries;
  measure: Measure;
  /** The measure of what usage costs. */
  amounts: Measure;
  only: ShownGroup | null;
  choice?: DayChoice;
}) {
  const all = useT();
  const t = all.usageOverview;
  const lang = useLang();
  const names = useMemo(() => calendarNames(lang), [lang]);
  const tipOf = useMemo(() => {
    const summary = summaryMeasures(all, amounts);
    return (steps: SeriesStep[], days: DayRange) => daysTip(steps, countedDaysText(days, all, names), { measure, summary, only, t: all });
  }, [all, names, amounts, measure, only]);
  const cells = useMemo(() => {
    const readings = series.buckets.map((step) => measure.read([step], only?.key ?? null));
    const limits = quartiles(readings.map((reading) => reading?.amount ?? 0));
    return series.buckets.map((step, index) => ({
      day: step.start,
      shade: shadeOf(readings[index]?.amount ?? 0, limits),
      tip: tipOf([step], { first: step.start, last: step.start }),
    }));
  }, [series, measure, only, tipOf]);
  const meta = t.heatmapMeta(measure.name);
  return (
    <ChartCard title={t.heatmap} aside={(
      <>
        {only ? `${t.onlyGroup(only.name)} · ${meta}` : meta}
        {choice && (
          <>
            <span className="pointer-coarse:hidden"> · {t.pickDays}</span>
            <span className="hidden pointer-coarse:inline"> · {t.pickDay}</span>
          </>
        )}
      </>
    )}>
      <CalendarHeatmap cells={cells} label={`${t.heatmap} · ${meta}`} monthNames={names.months} weekdayNames={names.weekdays}
        picker={choice && {
          recorded: choice.recorded,
          lit: choice.range === '1y' || choice.range === 'all' ? null : choice.days,
          picked: typeof choice.range === 'string' ? null : choice.range,
          tipOf: (days) => tipOf(series.buckets.filter((step) => isWithin(step.start, days)), days),
          onPick: choice.onPick,
        }} />
      <p className="flex items-center justify-end gap-1 text-xs text-muted-foreground">
        {t.less}
        {SHADES.map((shade) => <i key={shade} className="size-[13px] rounded-[3px]" style={{ background: shadeColor(shade) }} />)}
        {t.more}
      </p>
    </ChartCard>
  );
}
