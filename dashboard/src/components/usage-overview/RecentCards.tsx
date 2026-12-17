import type { ReactNode } from 'react';
import { UNASSIGNED, type SeriesScope, type SeriesStep, type UsageSeries } from '@/api/usageSeries';
import { useLang, useT, type Translations } from '@/i18n';
import { calendarNames } from './calendarNames';
import { ChartCard } from './ChartCard';
import { headline, nothingUsed, type Measure } from './measures';
import { SeriesTable } from './SeriesTable';
import { stepColumn, type ShownGroup } from './seriesView';
import { StackedColumns, type ChartColumn } from './StackedColumns';

/** A series with its groups as the page names and colours them. */
export interface ShownSeries {
  series: UsageSeries;
  groups: ShownGroup[];
}

function Nothing({ title, hint }: { title: string; hint?: string }) {
  return (
    <div className="flex h-[210px] flex-col items-center justify-center gap-1 text-center text-sm text-muted-foreground">
      <p className="font-medium text-foreground">{title}</p>
      {hint && <p>{hint}</p>}
    </div>
  );
}

/** Twenty-four hours without a number: they had no usage, or none that was metered. */
function QuietDay({ hours, week, lastUsed }: { hours: SeriesStep[]; week: SeriesStep[]; lastUsed: string }) {
  const text = useT().usageOverview;
  const at = `${lastUsed.slice(5, 10)} ${lastUsed.slice(11, 16)}`;
  // A host metered by now raises no doubt about single hours: there the day says that a session went unmetered.
  const dates = new Set(hours.map(({ start }) => start.slice(0, 10)));
  return nothingUsed([...hours, ...week.filter(({ start }) => dates.has(start))])
    ? <Nothing title={text.emptyDay} hint={text.emptyDayHint(at)} />
    : <Nothing title={text.unmeteredDay} hint={text.unmeteredDayHint(at)} />;
}

/** The last seven days and the last twenty-four hours side by side, and both as tables. */
export function RecentCards({ year, day, measure, only, scope, splitControl }: {
  year: ShownSeries;
  day: ShownSeries;
  measure: Measure;
  only: ShownGroup | null;
  scope: SeriesScope;
  splitControl: ReactNode;
}) {
  const t = useT();
  const text = t.usageOverview;
  const names = calendarNames(useLang());
  const singled = only?.key ?? null;
  const columns = (steps: SeriesStep[], groups: ShownGroup[], describe: (start: string) => { label: string; title: string }) =>
    steps.map((step, index) => stepColumn(step, groups, measure, {
      ...describe(step.start), only: singled, soFar: index === steps.length - 1, t,
    }));

  const week = year.series.buckets.slice(-7);
  const days = columns(week, year.groups, (start) => ({ label: start.slice(5), title: `${start} ${names.weekdayOf(start)}` }));
  const hours = columns(day.series.buckets, day.groups, (start) => ({
    label: Number(start.slice(11, 13)) % 3 === 0 ? start.slice(11, 13) : '',
    title: `${start.slice(5, 10)} ${start.slice(11, 16)}`,
  }));
  const sum = measure.read(week, singled);
  const meta = text.last7Meta(headline(measure, week, sum, week.length), headline(measure, week, sum));

  const lastUsed = year.series.last_used_at;
  const never = lastUsed === null && emptyLedger(scope, text);
  const quiet = day.series.buckets.every((step) => Object.keys(step.values).length === 0);
  const chart = (steps: SeriesStep[], drawn: ChartColumn[], title: string) => (
    measure.read(steps, null)?.amount === null
      ? <Nothing title={text.noAmounts} hint={text.noAmountsHint} />
      : <StackedColumns columns={drawn} format={measure.format} label={`${title} · ${measure.name}`} />
  );
  let hourly = chart(day.series.buckets, hours, text.last24);
  if (never) hourly = <Nothing {...never} />;
  else if (quiet && lastUsed !== null) hourly = <QuietDay hours={day.series.buckets} week={week} lastUsed={lastUsed} />;

  return (
    <>
      <div className="grid gap-3 lg:grid-cols-2">
        <ChartCard title={text.last7} aside={!never && (only ? `${text.onlyGroup(only.name)} · ${meta}` : meta)}>
          {never ? <Nothing {...never} /> : chart(week, days, text.last7)}
        </ChartCard>
        <ChartCard title={text.last24} aside={splitControl}>{hourly}</ChartCard>
      </div>
      {!never && (
        <details className="rounded-xl border bg-card px-4 py-2 text-sm">
          <summary className="cursor-pointer text-xs text-muted-foreground">{text.table}</summary>
          <div className="mt-2 space-y-4">
            <SeriesTable caption={`${text.last7} · ${measure.name}`} stepLabel={text.tableStep}
              columns={days} groups={year.groups} />
            {!quiet && (
              <SeriesTable caption={`${text.last24} · ${measure.name}`} stepLabel={text.tableStep}
                columns={hours} groups={day.groups} />
            )}
          </div>
        </details>
      )}
    </>
  );
}

/** What to say where nothing was ever metered: for everyone, for one project, or under another filter. */
function emptyLedger(scope: SeriesScope, text: Translations['usageOverview']): { title: string; hint?: string } {
  if (scope.node !== null || scope.harness !== '' || scope.project === UNASSIGNED) return { title: text.emptyScope };
  if (scope.project !== '') return { title: text.emptyProject, hint: text.emptyFreshHint };
  return { title: text.emptyFresh, hint: text.emptyFreshHint };
}
