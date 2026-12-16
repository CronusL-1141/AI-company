import type { ReactNode } from 'react';
import type { UsageSeries } from '@/api/usageSeries';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import { useT } from '@/i18n';
import { streaks } from '@/lib/usageChart';
import { FigureList } from './FigureList';
import { countLeftOut, headline, messagesMeasure, tokensMeasure, wholeCount, type Measure } from './measures';
import { incompleteDays } from './seriesView';

function Chip({ children, title }: { children: ReactNode; title?: string }) {
  return (
    <span title={title}
      className="inline-block rounded-full border border-amber-400/70 bg-amber-50 px-2 text-[11px] text-amber-900 dark:border-amber-700/70 dark:bg-amber-950/40 dark:text-amber-200">
      {children}
    </span>
  );
}

function Tile({ label, value, note, hint, incomplete, children }: {
  label: string;
  value: string;
  note: string;
  hint?: ReactNode;
  /** Days of the window whose usage is not all in the number. */
  incomplete?: [string, string] | null;
  /** More chips on what the number covers. */
  children?: ReactNode;
}) {
  const t = useT().usageOverview;
  const figure = <span className="text-2xl font-semibold tracking-tight tabular-nums">{value}</span>;
  return (
    <div className="rounded-xl border bg-card p-4">
      <p className="text-xs text-muted-foreground">{label}</p>
      <p className="mt-1">
        {hint ? (
          <Tooltip>
            <TooltipTrigger render={<button type="button" className="cursor-help rounded text-left focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none" />}>
              {figure}
            </TooltipTrigger>
            <TooltipContent>{hint}</TooltipContent>
          </Tooltip>
        ) : figure}
      </p>
      <p className="mt-0.5 text-[11px] text-muted-foreground">{note}</p>
      <div className="mt-1 flex flex-wrap gap-1 empty:hidden">
        {children}
        {incomplete && <Chip title={t.incompleteRange(...incomplete)}>{t.incomplete}</Chip>}
      </div>
    </div>
  );
}

/** What the last thirty days cost, what the number is, and what is not in it. */
function AmountTile({ series, amounts, catalog, incomplete }: {
  series: UsageSeries; amounts: Measure; catalog: string | null; incomplete: [string, string] | null;
}) {
  const t = useT().usageOverview;
  const month = series.buckets.slice(-30);
  const sum = amounts.read(month, null);
  const leftOut = sum?.leftOut ?? [];
  return (
    <Tile label={t.last30(amounts.name)} value={series.last_used_at === null ? '—' : headline(amounts, month, sum)}
      note={t.amountBasis} incomplete={incomplete}
      hint={sum && (
        <div className="space-y-1">
          <FigureList figures={sum.details} />
          {leftOut.length > 0 && (
            <>
              <p className="opacity-80">{t.leftOutTitle}</p>
              <FigureList figures={leftOut.map(({ name, messages }) => (
                { label: name ?? t.unknownModel, value: t.times(wholeCount(messages)) }))} />
              <p className="opacity-80">{t.leftOutHint}</p>
            </>
          )}
          {catalog && <p className="opacity-80">{t.amountHint(catalog)}</p>}
        </div>
      )}>
      {leftOut.length > 0 && <Chip title={t.leftOutHint}>{t.leftOutChip(wholeCount(countLeftOut(leftOut)))}</Chip>}
    </Tile>
  );
}

/**
 * The last thirty days in five numbers; a dash where there is nothing to count yet.
 * A sum over days without complete coverage says so beside the number.
 */
export function SummaryTiles({ series, amounts, catalog }: {
  series: UsageSeries;
  /** The measure of what usage costs. */
  amounts: Measure;
  /** Version of the list new requests are taken at. */
  catalog: string | null;
}) {
  const all = useT();
  const t = all.usageOverview;
  const month = series.buckets.slice(-30);
  const empty = series.last_used_at === null;
  const incomplete = empty ? null : incompleteDays(month);
  const shown = (figure: string) => (empty ? '—' : figure);
  const [messages, output] = [messagesMeasure(all), tokensMeasure(all, 'output_tokens')].map((measure) => {
    const sum = measure.read(month, null);
    return { value: shown(headline(measure, month, sum)), details: sum?.details };
  });
  const run = streaks(series.buckets.map((step) => step.active));
  return (
    <div className="grid grid-cols-2 gap-3 *:first:col-span-2 lg:grid-cols-5 lg:*:first:col-span-1">
      <AmountTile series={series} amounts={amounts} catalog={catalog} incomplete={incomplete} />
      <Tile label={t.last30(t.measureMessages)} value={messages.value} note={t.messagesNote} incomplete={incomplete} />
      <Tile label={t.last30(t.outputTile)} value={output.value} note={t.outputNote} incomplete={incomplete}
        hint={output.details && <FigureList figures={output.details} />} />
      <Tile label={t.last30(t.activeDays)} value={shown(t.days(month.filter((step) => step.active).length))}
        note={t.activeDaysNote} hint={t.activeDaysHint} />
      <Tile label={t.streak} value={shown(t.days(run.current))} note={empty ? '' : t.streakNote(run.longest)}
        hint={t.streakHint} />
    </div>
  );
}
