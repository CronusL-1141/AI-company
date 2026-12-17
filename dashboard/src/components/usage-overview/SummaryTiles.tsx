import type { ReactNode } from 'react';
import type { UsageSeries } from '@/api/usageSeries';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import { useT } from '@/i18n';
import { streaks } from '@/lib/usageChart';
import { FigureList } from './FigureList';
import { headline, leftOutNotes, messagesMeasure, NO_NUMBER, tokensMeasure, type Measure, type Reading } from './measures';

function Tile({ label, value, note, details }: {
  label: string;
  value: string;
  note?: string;
  /** What the number is made of, where pointing at it says more than it does. */
  details?: ReactNode;
}) {
  const figure = <span className="text-2xl font-semibold tracking-tight tabular-nums">{value}</span>;
  return (
    <div className="rounded-xl border bg-card p-4">
      <p className="text-xs text-muted-foreground">{label}</p>
      <p className="mt-1">
        {details ? (
          <Tooltip>
            <TooltipTrigger render={<button type="button" className="cursor-help rounded text-left focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none" />}>
              {figure}
            </TooltipTrigger>
            <TooltipContent>{details}</TooltipContent>
          </Tooltip>
        ) : figure}
      </p>
      {note && <p className="mt-0.5 text-[11px] text-muted-foreground">{note}</p>}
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

/** The last thirty days in five numbers; a dash where there is nothing to count yet. */
export function SummaryTiles({ series, amounts }: {
  series: UsageSeries;
  /** The measure of what usage costs. */
  amounts: Measure;
}) {
  const all = useT();
  const t = all.usageOverview;
  const month = series.buckets.slice(-30);
  const empty = series.last_used_at === null;
  const shown = (figure: string) => (empty ? NO_NUMBER : figure);
  const [amount, messages, output] = [amounts, messagesMeasure(all), tokensMeasure(all, 'output_tokens')].map((measure) => {
    const sum = measure.read(month, null);
    return { value: shown(headline(measure, month, sum)), details: sum && <Details reading={sum} /> };
  });
  const run = streaks(series.buckets.map((step) => step.active));
  return (
    <div className="grid grid-cols-2 gap-3 *:first:col-span-2 lg:grid-cols-5 lg:*:first:col-span-1">
      <Tile label={t.last30(amounts.name)} {...amount} />
      <Tile label={t.last30(t.measureMessages)} value={messages.value} />
      <Tile label={t.last30(t.outputTile)} {...output} />
      <Tile label={t.last30(t.activeDays)} value={shown(t.days(month.filter((step) => step.active).length))} />
      <Tile label={t.streak} value={shown(t.days(run.current))} note={empty ? undefined : t.streakNote(run.longest)} />
    </div>
  );
}
