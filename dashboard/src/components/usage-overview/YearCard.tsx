import { useMemo } from 'react';
import type { UsageSeries } from '@/api/usageSeries';
import { useLang, useT } from '@/i18n';
import { quartiles, shadeOf } from '@/lib/usageChart';
import { calendarNames } from './calendarNames';
import { CalendarHeatmap, shadeColor } from './CalendarHeatmap';
import { ChartCard } from './ChartCard';
import type { Measure } from './measures';
import { dayTip, type ShownGroup } from './seriesView';

const SHADES = [0, 1, 2, 3, 4];

/** The year, a cell a day. The shades are quarters of the days shown, so they move with the measure and the group. */
export function YearCard({ series, measure, only }: { series: UsageSeries; measure: Measure; only: ShownGroup | null }) {
  const all = useT();
  const t = all.usageOverview;
  const names = calendarNames(useLang());
  const cells = useMemo(() => {
    const readings = series.buckets.map((step) => measure.read([step], only?.key ?? null));
    const limits = quartiles(readings.map((reading) => reading?.amount ?? 0));
    return series.buckets.map((step, index) => {
      const reading = readings[index];
      return {
        day: step.start,
        shade: shadeOf(reading?.amount ?? 0, limits),
        tip: dayTip(step, reading, only, all),
      };
    });
  }, [series, measure, only, all]);
  const meta = t.heatmapMeta(measure.name);
  return (
    <ChartCard title={t.heatmap} aside={only ? `${t.onlyGroup(only.name)} · ${meta}` : meta}>
      <CalendarHeatmap cells={cells} label={`${t.heatmap} · ${meta}`} monthNames={names.months} weekdayNames={names.weekdays} />
      <p className="flex items-center justify-end gap-1 text-xs text-muted-foreground">
        {t.less}
        {SHADES.map((shade) => <i key={shade} className="size-[13px] rounded-[3px]" style={{ background: shadeColor(shade) }} />)}
        {t.more}
      </p>
    </ChartCard>
  );
}
