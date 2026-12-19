import { UNASSIGNED, type SeriesAnswer, type SeriesStep } from '@/api/usageSeries';
import { useState } from 'react';
import { FoldToggle } from '@/components/desk/Fold';
import { SegmentedControl } from '@/components/shared/SegmentedControl';
import { Skeleton } from '@/components/ui/skeleton';
import { useT } from '@/i18n';
import { ChartCard } from './ChartCard';
import { useChartTip } from './ChartTip';
import { LoadFailed } from './LoadFailed';
import { headline, leftOutNotes, stated, type Measure, type Reading } from './measures';
import { shownGroups, type ShownGroup } from './seriesView';

/** Rows shown before the rest are folded; one more than this is shown whole. */
const SHOWN = 6;

export type Period = 'month' | 'year';
export const PROJECT_DAYS: Record<Period, number> = { month: 30, year: 365 };

interface ProjectRow {
  key: string;
  name: string;
  reading: Reading;
}

/** The projects used in these steps, the most first; those without a number after them, usage without a project last. */
function projectRows(projects: ShownGroup[], steps: SeriesStep[], measure: Measure): ProjectRow[] {
  const last = ({ key }: ProjectRow) => Number(key === UNASSIGNED);
  return projects
    .flatMap(({ key, name }) => {
      const reading = measure.read(steps, key);
      return reading ? [{ key, name, reading }] : [];
    })
    .sort((a, b) => last(a) - last(b) || (b.reading.amount ?? -1) - (a.reading.amount ?? -1));
}

/**
 * What each project used over the last year or thirty days. Every project with usage has its row:
 * its answer is unfolded, where the charts fold the projects beyond their colours into one.
 * Pressing a row narrows the page to that project.
 */
export function ProjectUsage({ query: { data, error }, measureOf, period, onPeriod, projectNames, onProject }: {
  /** The last year by project. */
  query: { data: SeriesAnswer | undefined; error: Error | null };
  /** The measure the page shows, for the steps of this answer. */
  measureOf: (answer: SeriesAnswer) => Measure;
  period: Period;
  onPeriod: (period: Period) => void;
  /** Names of the projects other computers brought. */
  projectNames: ReadonlyMap<string, string>;
  onProject: (key: string) => void;
}) {
  const t = useT();
  const text = t.usageOverview;
  const { bind, tip } = useChartTip();
  const [all, setAll] = useState(false);
  if (error) return <LoadFailed error={error} />;
  if (!data) return <Skeleton className="h-64 w-full" />;
  if (data.usage.groups.length === 0) return null;

  const measure = measureOf(data);
  const steps = data.usage.buckets.slice(-PROJECT_DAYS[period]);
  const rows = projectRows(shownGroups(data.usage, t, undefined, projectNames), steps, measure);
  const most = Math.max(...rows.map(({ reading }) => reading.amount ?? 0));
  const folds = rows.length > SHOWN + 1;
  return (
    <ChartCard title={text.projects} aside={(
      <div className="flex flex-wrap items-center gap-2">
        {text.projectsSum(measure.name, headline(measure, steps, measure.read(steps, null)))}
        <SegmentedControl small label={text.periodLabel} value={period} onChange={onPeriod}
          options={[{ value: 'month', label: text.periodMonth }, { value: 'year', label: text.periodYear }]} />
      </div>
    )}>
      {rows.length === 0 && <p className="text-sm text-muted-foreground">{text.emptyScope}</p>}
      <ul>
        {(folds && !all ? rows.slice(0, SHOWN) : rows).map(({ key, name, reading }) => (
          <li key={key}>
            <button type="button" data-project={key} onClick={() => onProject(key)}
              {...bind({ title: name, rows: reading.details, notes: [...leftOutNotes(t, reading), text.projectsHint] })}
              className="grid w-full cursor-pointer grid-cols-[minmax(0,1fr)_auto] items-center gap-x-3 gap-y-1 rounded px-1.5 py-1 text-left text-sm hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none sm:grid-cols-[minmax(0,11rem)_minmax(0,1fr)_7.5rem]">
              <span data-cell="name" className="truncate">{name}</span>
              <span className="order-last col-span-2 sm:order-none sm:col-span-1">
                <i className="block h-2.5 rounded-r" style={{
                  width: reading.amount ? `max(2px, ${(reading.amount / most) * 100}%)` : 0,
                  background: key === UNASSIGNED ? 'var(--series-unassigned)' : 'var(--heat-3)',
                }} />
              </span>
              <span data-cell="figure" className="text-right tabular-nums">{stated(measure, reading)}</span>
            </button>
          </li>
        ))}
      </ul>
      {folds && <FoldToggle open={all} onToggle={() => setAll(!all)}>{text.moreProjects(rows.length - SHOWN)}</FoldToggle>}
      {tip}
    </ChartCard>
  );
}
