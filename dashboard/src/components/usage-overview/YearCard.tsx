import { useMemo } from 'react';
import type { UsageSeries } from '@/api/usageSeries';
import { useLang, useT } from '@/i18n';
import { quartiles, shadeOf } from '@/lib/usageChart';
import { calendarNames } from './calendarNames';
import { CalendarHeatmap, HeatmapSwatch } from './CalendarHeatmap';
import { ChartCard } from './ChartCard';
import type { Measure } from './measures';
import { dayTip, type ShownGroup } from './seriesView';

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
        state: step.state,
        shade: reading?.amount === null ? null : shadeOf(reading?.amount ?? 0, limits),
        tip: dayTip(step, reading, only, all),
      };
    });
  }, [series, measure, only, all]);
  const meta = t.heatmapMeta(measure.name);
  return (
    <ChartCard title={t.heatmap} aside={only ? `${t.onlyGroup(only.name)} · ${meta}` : meta}>
      <CalendarHeatmap cells={cells} label={`${t.heatmap} · ${meta}`} monthNames={names.months} weekdayNames={names.weekdays} />
      <div className="flex flex-wrap items-center justify-between gap-x-6 gap-y-1 text-xs text-muted-foreground">
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
          <span className="inline-flex items-center gap-1.5">
            <HeatmapSwatch state="no_record" />
            {series.recorded_from ? t.noRecordSince(series.recorded_from) : t.noRecord}
          </span>
          <span className="inline-flex items-center gap-1.5"><HeatmapSwatch state="unmeasured" />{t.unmeasured}</span>
          <span className="inline-flex items-center gap-1.5"><HeatmapSwatch state="partial" shade={2} />{t.partial}</span>
          {cells.some(({ shade }) => shade === null) && (
            <span className="inline-flex items-center gap-1.5"><HeatmapSwatch state="measured" shade={null} />{t.usedWithoutAmount}</span>
          )}
        </div>
        <span className="inline-flex items-center gap-1">
          {t.less}
          {[0, 1, 2, 3, 4].map((shade) => <HeatmapSwatch key={shade} state="measured" shade={shade} />)}
          {t.more}
        </span>
      </div>
    </ChartCard>
  );
}
