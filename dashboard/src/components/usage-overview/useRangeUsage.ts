import { useMemo, useState } from 'react';
import {
  DAY_BY_HOUR, useUsageSeries, YEAR_BY_DAY,
  type SeriesAnswer, type SeriesScope, type SeriesSplit, type SeriesStep, type SeriesSteps,
} from '@/api/usageSeries';
import {
  daysOf, isWithin, settledRange, stepUnit,
  type DayRange, type RecordedDays, type StepUnit, type UsageRange,
} from '@/lib/usageRange';

/** An answer, and the steps of it that a range is made of. */
export interface RangeSteps {
  answer: SeriesAnswer;
  steps: SeriesStep[];
}

/** Everything the page shows of one range, and the year its heatmap always shows. */
export interface RangeUsage {
  year: SeriesAnswer;
  recorded: RecordedDays;
  range: UsageRange;
  days: DayRange;
  unit: StepUnit;
  /** What its numbers add up: its days, or the last twenty-four hours. */
  counted: RangeSteps;
  /** What its trend is drawn from: the same, or the hours of its one day. */
  drawn: RangeSteps;
  /** What its numbers add up, by project, every one apart; absent where not asked for or not come. */
  projects: RangeSteps | null;
  /** The steps that tell a lack of use from a lack of metering. */
  evidence: SeriesStep[];
}

/** The steps to ask for. Days within the last year are in the answer the page has anyway. */
function stepsFor(range: UsageRange, days: DayRange | null, yearFrom: string | undefined): { counted: SeriesSteps; drawn: SeriesSteps } {
  if (range === '24h') return { counted: DAY_BY_HOUR, drawn: DAY_BY_HOUR };
  if (days === null || yearFrom === undefined) return { counted: YEAR_BY_DAY, drawn: YEAR_BY_DAY };
  const counted: SeriesSteps = days.first < yearFrom ? { grain: 'day', span: days } : YEAR_BY_DAY;
  return { counted, drawn: stepUnit(range, days) === 'hour' ? { grain: 'hour', span: days } : counted };
}

const dateOf = ({ start }: SeriesStep) => start.slice(0, 10);

function within(answer: SeriesAnswer, days: DayRange): RangeSteps {
  return { answer, steps: answer.usage.buckets.filter((step) => isWithin(dateOf(step), days)) };
}

/** What the year by day says besides its usage: the service's today, and since when there are records. */
function recordedDays({ usage }: SeriesAnswer): RecordedDays | null {
  const today = usage.buckets.at(-1);
  return today ? { first: usage.recorded_from, today: today.start } : null;
}

/**
 * The usage of a range. While one is on its way, or its split is, the view before it stays (`pending`),
 * all parts of it together, so that what is shown always adds up; another scope's never does.
 */
export function useRangeUsage(asked: UsageRange, split: SeriesSplit, scope: SeriesScope, byProject: boolean) {
  const owner = `${scope.project} ${scope.harness}`;
  const [last, setLast] = useState<{ owner: string; usage: RangeUsage } | null>(null);
  const before = last?.owner === owner ? last.usage : null;

  const year = useUsageSeries(YEAR_BY_DAY, split, scope);
  // Every split of the year has the same days: the one before does until this one has come.
  const known = year.data ?? before?.year;
  const recorded = useMemo(() => (known ? recordedDays(known) : null), [known]);
  const range = useMemo(() => (recorded ? settledRange(asked, recorded) : asked), [asked, recorded]);
  const wanted = stepsFor(range, recorded && daysOf(range, recorded), known?.usage.buckets[0]?.start);
  const counted = useUsageSeries(wanted.counted, split, scope);
  const drawn = useUsageSeries(wanted.drawn, split, scope);
  const projects = useUsageSeries(wanted.counted, 'project', scope, { fold: false, enabled: byProject });

  const days = useMemo<DayRange | null>(() => {
    if (!recorded) return null;
    // Late in the evening the last twenty-four hours are all of today's.
    const hours = range === '24h' ? counted.data?.usage.buckets ?? [] : [];
    return hours.length > 0 ? { first: dateOf(hours[0]), last: dateOf(hours[hours.length - 1]) } : daysOf(range, recorded);
  }, [range, recorded, counted.data]);
  const usage = useMemo<RangeUsage | null>(() => {
    if (!recorded || !days || !year.data || !counted.data || !drawn.data) return null;
    const sums = within(counted.data, days);
    return {
      year: year.data, recorded, range, days, unit: stepUnit(range, days),
      counted: sums,
      drawn: within(drawn.data, days),
      projects: projects.data ? within(projects.data, days) : null,
      // An hour does not say that a session of its day went unmetered: the day does.
      evidence: range === '24h' ? [...sums.steps, ...within(year.data, days).steps] : sums.steps,
    };
  }, [range, recorded, days, year.data, counted.data, drawn.data, projects.data]);

  const whole = !byProject || projects.data !== undefined || projects.error !== null;
  const shown = usage && (whole || !before) ? usage : before;
  if (shown && shown !== before) setLast({ owner, usage: shown });

  return {
    /** The range asked for as it can be shown, its days, and those there are to pick: all of it before its usage has come. */
    range, days, recorded,
    /** The usage to show: the range's, or what stands in for it (`pending`). */
    shown,
    pending: shown !== usage,
    error: year.error ?? counted.error ?? drawn.error,
    projectsError: projects.error,
  };
}
