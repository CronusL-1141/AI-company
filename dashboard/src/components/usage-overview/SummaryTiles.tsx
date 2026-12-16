import type { ReactNode } from 'react';
import { addValues, type UsageSeries } from '@/api/usageSeries';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import { useT } from '@/i18n';
import { streaks } from '@/lib/usageChart';
import { FigureList } from './FigureList';
import { layerRows, measuresOf } from './measures';
import { incompleteDays } from './seriesView';

function Tile({ label, value, note, hint, incomplete }: {
  label: string;
  value: string;
  note: string;
  hint?: ReactNode;
  /** Days of the window whose usage is not all in the number. */
  incomplete?: [string, string] | null;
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
      {incomplete && (
        <p className="mt-1 inline-block rounded-full border border-amber-400/70 bg-amber-50 px-2 text-[11px] text-amber-900 dark:border-amber-700/70 dark:bg-amber-950/40 dark:text-amber-200"
          title={t.incompleteRange(...incomplete)}>
          {t.incomplete}
        </p>
      )}
    </div>
  );
}

/**
 * The last thirty days in four numbers; a dash where there is nothing to count yet.
 * A sum over days without complete coverage says so beside the number.
 */
export function SummaryTiles({ series }: { series: UsageSeries }) {
  const all = useT();
  const t = all.usageOverview;
  const month = series.buckets.slice(-30);
  const used = addValues(month.flatMap((step) => Object.values(step.values)));
  const empty = series.last_used_at === null;
  const incomplete = empty ? null : incompleteDays(month);
  const shown = (figure: string) => (empty ? '—' : figure);
  const [output, messages] = measuresOf(all, 'output_tokens').map(
    (measure) => shown(used ? measure.format(measure.read(used) ?? 0) : '0'));
  const run = streaks(series.buckets.map((step) => step.active));
  return (
    <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
      <Tile label={t.last30(t.measureMessages)} value={messages} note={t.messagesNote} incomplete={incomplete} />
      <Tile label={t.last30(t.outputTile)} value={output} note={t.outputNote} incomplete={incomplete}
        hint={used && <FigureList figures={layerRows(all, used, 'output_tokens')} />} />
      <Tile label={t.last30(t.activeDays)} value={shown(t.days(month.filter((step) => step.active).length))}
        note={t.activeDaysNote} hint={t.activeDaysHint} />
      <Tile label={t.streak} value={shown(t.days(run.current))} note={empty ? '' : t.streakNote(run.longest)}
        hint={t.streakHint} />
    </div>
  );
}
