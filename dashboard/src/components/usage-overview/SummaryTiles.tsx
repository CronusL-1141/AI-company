import type { ReactNode } from 'react';
import type { SeriesStep, UsageSeries } from '@/api/usageSeries';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import { useT, type Translations } from '@/i18n';
import { streaks } from '@/lib/usageChart';
import { FigureList } from './FigureList';
import { headline, leftOutNotes, messagesMeasure, NO_NUMBER, tokensMeasure, type Measure, type Reading } from './measures';

/** The three that sum up any stretch of time, whatever the charts are drawn by; `amounts` is the measure of what it costs. */
export function summaryMeasures(t: Translations, amounts: Measure): Measure[] {
  return [amounts, messagesMeasure(t), tokensMeasure(t, 'output_tokens')];
}

/** One figure as the overview's: the number, what it counts, and a note under them. */
function Tile({ label, value, note, details }: {
  label: string;
  value: string;
  note?: string;
  /** What the number is made of, where pointing at it says more than it does. */
  details?: ReactNode;
}) {
  return (
    <div className={value === NO_NUMBER ? 'nil' : undefined}>
      <dd className="num">
        {details ? (
          <Tooltip>
            <TooltipTrigger render={<button type="button" className="cursor-help rounded text-left focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none" />}>
              {value}
            </TooltipTrigger>
            <TooltipContent>{details}</TooltipContent>
          </Tooltip>
        ) : value}
      </dd>
      <dt>{label}</dt>
      {note && <small>{note}</small>}
    </div>
  );
}

function Details({ reading }: { reading: Reading }) {
  const t = useT();
  return (
    <div className="space-y-1">
      <FigureList figures={reading.details} />
      {leftOutNotes(t, reading).map((note) => <p key={note} className="opacity-80">{note}</p>)}
    </div>
  );
}

/**
 * A range in five numbers under its name; a dash where there is nothing to count yet. The run of days
 * in use is the one up to today, whatever the range.
 */
export function SummaryTiles({ name, steps, evidence = steps, byHour = false, year, amounts }: {
  name: string;
  /** What the numbers add up. */
  steps: SeriesStep[];
  /** The steps that tell a lack of use from a lack of metering, where those are not the same. */
  evidence?: SeriesStep[];
  /** Whether the hours in use are counted, not the days. */
  byHour?: boolean;
  /** The last year by day. */
  year: UsageSeries;
  /** The measure of what usage costs. */
  amounts: Measure;
}) {
  const all = useT();
  const t = all.usageOverview;
  const empty = year.last_used_at === null;
  const shown = (figure: string) => (empty ? NO_NUMBER : figure);
  const run = streaks(year.buckets.map((step) => step.active));
  const active = steps.filter((step) => step.active);
  // One day comes by the hour.
  const activeDays = new Set(active.map(({ start }) => start.slice(0, 10))).size;
  return (
    <section className="d-panel d-state d-sum" aria-label={name}>
      <p className="d-meta">{name}</p>
      <dl>
        {summaryMeasures(all, amounts).map((measure) => {
          const sum = measure.read(steps, null);
          const figure = headline(measure, evidence, sum);
          const saysMore = sum && (sum.details.length > 1 || sum.leftOut > 0 || sum.details[0].value !== figure);
          return <Tile key={measure.id} label={measure.name} value={shown(figure)} details={saysMore && <Details reading={sum} />} />;
        })}
        <Tile label={byHour ? t.activeHours : t.activeDays} value={shown(byHour ? t.hours(active.length) : t.days(activeDays))} />
        <Tile label={t.streak} value={shown(t.days(run.current))} note={empty ? undefined : t.streakNote(run.longest)} />
      </dl>
    </section>
  );
}
