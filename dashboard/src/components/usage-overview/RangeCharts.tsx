import type { ReactNode } from 'react';
import type { SeriesAnswer, SeriesScope } from '@/api/usageSeries';
import { useLang, useT } from '@/i18n';
import { calendarNames } from './calendarNames';
import type { Measure } from './measures';
import { ProjectUsage } from './ProjectUsage';
import { rangeName } from './rangeText';
import { SeriesLegend } from './SeriesLegend';
import { shownGroups } from './seriesView';
import { SummaryTiles } from './SummaryTiles';
import { TrendCard } from './TrendCard';
import type { RangeUsage } from './useRangeUsage';
import { YearCard, type DayChoice } from './YearCard';

/** The ways to count usage there are, the one picked, and the one of what it costs. */
export interface Measures {
  options: Measure[];
  measure: Measure;
  amounts: Measure;
}

/** What stands in for a range on its way fades; the heatmap does not, it is the same year for every range. */
const STAND_IN = 'transition-opacity group-aria-busy:opacity-50 empty:hidden';

/** The usage of one range: its five numbers, the year it is picked from, each project's part, and its trend. */
export function RangeCharts({ usage, pending, choice, measuresOver, scope, projectNames, projectsError, onProject, only, onOnly, splitControl }: {
  usage: RangeUsage;
  /** Whether this is what was there before, the range chosen (`choice`) being on its way. */
  pending: boolean;
  choice: DayChoice;
  measuresOver: (answers: SeriesAnswer[]) => Measures;
  scope: SeriesScope;
  /** Names of the projects other computers brought. */
  projectNames: ReadonlyMap<string, string>;
  projectsError: Error | null;
  /** Goes into a project, where there are several to choose from. */
  onProject?: (key: string) => void;
  /** The group singled out in the legend. */
  only: string | null;
  onOnly: (key: string | null) => void;
  splitControl: ReactNode;
}) {
  const t = useT();
  const names = calendarNames(useLang());
  const { year, range, recorded, counted, drawn, projects, evidence } = usage;
  const name = rangeName(range, recorded, t, names);
  const { measure, amounts } = measuresOver([year, counted.answer, drawn.answer]);
  // The year's groups are always there; a range before it may have others.
  const groups = [...new Map([year, counted.answer]
    .flatMap((answer) => shownGroups(answer.usage, t, projectNames)).map((group) => [group.key, group])).values()];
  const singled = groups.find(({ key }) => key === only) ?? null;
  return (
    <div className="group space-y-3" aria-busy={pending}>
      <div className={STAND_IN}>
        <SummaryTiles name={name} steps={counted.steps} evidence={evidence} byHour={range === '24h'} year={year.usage} amounts={amounts} />
      </div>
      <YearCard series={year.usage} measure={measure} amounts={amounts} only={singled} choice={choice} />
      {onProject && (
        <div className={STAND_IN}>
          <ProjectUsage usage={projects} error={projectsError} name={name} evidence={evidence}
            measureOf={(answer) => measuresOver([answer]).measure} projectNames={projectNames} onProject={onProject} />
        </div>
      )}
      <div className={`space-y-3 ${STAND_IN}`}>
        <TrendCard usage={usage} groups={groups} measure={measure} only={singled} scope={scope} splitControl={splitControl}
          legend={groups.length > 0 && <SeriesLegend groups={groups} only={singled?.key ?? null} onOnly={onOnly} />} />
      </div>
    </div>
  );
}
