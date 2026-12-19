import { useT } from '@/i18n';
import { cn } from '@/lib/utils';

/** A project's four task figures; null when it was not read, never 0. */
export interface FigureCounts {
  done: number | null;
  doing: number | null;
  stuck: number | null;
  todo: number | null;
}
export type FigureKey = keyof FigureCounts;

const FIGURES = [['done', 's-done'], ['doing', 's-doing'], ['stuck', 's-stuck'], ['todo', 's-todo']] as const;

const shown = (value: number | null) => (value === null ? '—' : String(value));

/** The four figures as one bar; none when a figure was not read, for a bar cannot leave one out. */
function Pieces({ counts, label }: { counts: FigureCounts; label: string }) {
  const values = FIGURES.map(([key, piece]) => [counts[key], piece] as const);
  if (values.some(([value]) => value === null)) return null;
  const parts = values.filter(([value]) => value);
  return (
    <span className={parts.length ? 'd-pcs' : 'd-pcs empty'} role="img" aria-label={label}>
      {parts.map(([value, piece]) => <i key={piece} className={piece} style={{ flex: `${value} 0 0` }} />)}
    </span>
  );
}

/**
 * Where a project's tasks stand: done in 7 days, in progress, stuck, to do, and the bar of the four.
 * With `onPick` every figure is a button (the task wall filters by it); `picked` is the one pressed.
 */
export function Figures({ counts, onPick, picked, compact = false }: {
  counts: FigureCounts;
  onPick?: (key: FigureKey) => void;
  picked?: FigureKey | null;
  compact?: boolean;
}) {
  const desk = useT().desk;
  return (
    <div className={cn('d-state', compact && 'compact')}>
      <dl>
        {FIGURES.map(([key, piece]) => {
          const body = (
            <>
              <dd className="num">{shown(counts[key])}</dd>
              <dt><i className={piece} />{desk.figures[key]}</dt>
            </>
          );
          return onPick ? (
            <button key={key} type="button" className={cn('d-fig', !counts[key] && 'nil')}
              aria-pressed={picked === key} onClick={() => onPick(key)}>
              {body}
            </button>
          ) : <div key={key} className={counts[key] ? undefined : 'nil'}>{body}</div>;
        })}
      </dl>
      <Pieces
        counts={counts}
        label={desk.figuresLabel(shown(counts.done), shown(counts.doing), shown(counts.stuck), shown(counts.todo))}
      />
    </div>
  );
}
