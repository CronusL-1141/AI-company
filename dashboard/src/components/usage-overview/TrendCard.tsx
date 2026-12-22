import type { ReactNode } from 'react';
import { UNASSIGNED, type SeriesScope } from '@/api/usageSeries';
import { useLang, useT, type Translations } from '@/i18n';
import { calendarNames } from './calendarNames';
import { ChartCard } from './ChartCard';
import { headline, nothingUsed, type Measure } from './measures';
import { SeriesTable } from './SeriesTable';
import type { ShownGroup } from './seriesView';
import { StackedColumns } from './StackedColumns';
import { trendColumns } from './trendColumns';
import type { RangeUsage } from './useRangeUsage';

/** What stands in a chart's place: that there is no number, and why. */
interface Absence {
  title: string;
  hints: string[];
}

/** What to say where nothing was ever metered: for everyone, for one project, or under another filter. */
function emptyLedger(scope: SeriesScope, text: Translations['usageOverview']): Absence {
  if (scope.harness !== '' || scope.project === UNASSIGNED) return { title: text.emptyScope, hints: [] };
  return { title: scope.project === '' ? text.emptyFresh : text.emptyProject, hints: [text.emptyFreshHint] };
}

/** Why a range has nothing to draw; null where it has. */
function absence(
  { year, recorded, days, drawn, evidence }: RangeUsage, measure: Measure, scope: SeriesScope, text: Translations['usageOverview'],
): Absence | null {
  const lastUsed = year.usage.last_used_at;
  if (lastUsed === null) return emptyLedger(scope, text);
  const sum = measure.read(drawn.steps, null);
  if (sum) return sum.amount === null ? { title: text.noAmounts, hints: [text.noAmountsHint] } : null;
  const hints = days.last >= recorded.today ? [text.lastUsed(`${lastUsed.slice(5, 10)} ${lastUsed.slice(11, 16)}`)] : [];
  return nothingUsed(evidence) ? { title: text.emptyRange, hints }
    : { title: text.unmeteredRange, hints: [text.unmeteredHint, ...hints] };
}

/** The usage of a range over time, by the hour, the day or the week as its title says; under it the legend, then the same as a table. */
export function TrendCard({ usage, groups, measure, only, scope, splitControl, legend }: {
  usage: RangeUsage;
  groups: ShownGroup[];
  measure: Measure;
  only: ShownGroup | null;
  scope: SeriesScope;
  splitControl: ReactNode;
  legend: ReactNode;
}) {
  const t = useT();
  const text = t.usageOverview;
  const names = calendarNames(useLang());
  const title = text.trendBy[usage.unit];
  const label = `${title} · ${measure.name}`;
  const missing = absence(usage, measure, scope, text);
  const columns = missing ? [] : trendColumns(usage, groups, measure, { only: only?.key ?? null, t, names });
  const drawn = new Set(columns.flatMap(({ parts }) => parts.map(({ key }) => key)));
  return (
    <>
      <ChartCard title={title} aside={(
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          {!missing && <span>{sumOf(usage, measure, only, text)}</span>}
          {splitControl}
        </div>
      )}>
        {missing ? (
          <div className="flex h-[210px] flex-col items-center justify-center gap-1 text-center text-sm text-muted-foreground">
            <p className="font-medium text-foreground">{missing.title}</p>
            {missing.hints.map((hint) => <p key={hint}>{hint}</p>)}
          </div>
        ) : <StackedColumns columns={columns} format={measure.format} label={label} />}
      </ChartCard>
      {legend}
      {!missing && (
        <details className="rounded-xl border bg-card px-4 py-2 text-sm">
          <summary className="cursor-pointer text-xs text-muted-foreground">{text.table}</summary>
          <div className="mt-2">
            <SeriesTable caption={label} stepLabel={text.tableStep} columns={columns} groups={groups.filter(({ key }) => drawn.has(key))} />
          </div>
        </details>
      )}
    </>
  );
}

/** What the trend comes to; over several days their mean too, taken over those there are records of. */
function sumOf({ counted: { steps }, evidence, unit }: RangeUsage, measure: Measure, only: ShownGroup | null, text: Translations['usageOverview']): string {
  const sum = measure.read(steps, only?.key ?? null);
  const whole = headline(measure, evidence, sum);
  const recordedDays = steps.filter(({ state }) => state !== 'no_record').length;
  const meta = unit === 'hour' ? text.trendSum(whole) : text.trendMeta(headline(measure, evidence, sum, recordedDays), whole);
  return only ? `${text.onlyGroup(only.name)} · ${meta}` : meta;
}
