import { useState } from 'react';
import { UNASSIGNED, type SeriesStep, type UsageSeries } from '@/api/usageSeries';
import { FoldToggle } from '@/components/desk/Fold';
import { useT } from '@/i18n';
import { ChartCard } from './ChartCard';
import { useChartTip } from './ChartTip';
import { headline, leftOutNotes, nothingUsed, stated, type Measure, type Reading } from './measures';
import { shownGroups, type ShownGroup } from './seriesView';

/** Rows shown before the rest are folded; one more than this is shown whole. */
const SHOWN = 6;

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
 * What each project used over the range. Every project with usage has its row, where the charts
 * fold the projects beyond their colours into one.
 * Pressing a row narrows the page to that project.
 */
export function ProjectUsage({ series, measure, name, evidence, projectNames, onProject }: {
  /** The range by project, every one apart. */
  series: UsageSeries;
  /** The measure the page shows, for the steps of this series. */
  measure: Measure;
  /** What the range is called. */
  name: string;
  /** The steps that tell a lack of use from a lack of metering. */
  evidence: SeriesStep[];
  /** Names of the projects other computers brought. */
  projectNames: ReadonlyMap<string, string>;
  onProject: (key: string) => void;
}) {
  const t = useT();
  const text = t.usageOverview;
  const { bind, tip } = useChartTip();
  const [all, setAll] = useState(false);
  if (series.last_used_at === null) return null;

  const steps = series.buckets;
  const rows = projectRows(shownGroups(series, t, projectNames), steps, measure);
  const most = Math.max(...rows.map(({ reading }) => reading.amount ?? 0));
  const folds = rows.length > SHOWN + 1;
  return (
    <ChartCard title={text.projects} aside={text.projectsSum(name, measure.name, headline(measure, evidence, measure.read(steps, null)))}>
      {rows.length === 0 && <p className="text-sm text-muted-foreground">{nothingUsed(evidence) ? text.emptyRange : text.unmeteredRange}</p>}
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
