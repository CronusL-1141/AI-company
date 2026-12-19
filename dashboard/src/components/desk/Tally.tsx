import { cn } from '@/lib/utils';

/** One number of a tally: null when it was not read, which shows a dash, never 0. */
export interface TallyItem {
  key: string;
  label: string;
  value: number | string | null;
  /** Says more about the number while the pointer rests on its label. */
  hint?: string;
  /** A short second line under the label. */
  note?: string;
  tone?: 'warn' | 'bad' | 'ok';
}

const shown = (value: TallyItem['value']) => {
  if (value === null) return '—';
  return typeof value === 'number' ? value.toLocaleString() : value;
};

/**
 * A row of labelled numbers in the overview's figure style, as many as fit a line. With `onPick` each
 * number is a button that picks what the page lists below it; `picked` is the one pressed.
 */
export function Tally({ items, onPick, picked, label }: {
  items: TallyItem[];
  onPick?: (key: string) => void;
  picked?: string | null;
  /** Names the row for whoever cannot see it. */
  label?: string;
}) {
  return (
    <div className="d-state d-tally" role={label ? 'group' : undefined} aria-label={label}>
      <dl>
        {items.map((item) => {
          const nil = item.value === null || item.value === 0;
          const body = (
            <>
              <dd className={cn('num', item.tone)}>{shown(item.value)}</dd>
              <dt title={item.hint}>{item.label}</dt>
              {item.note && <small>{item.note}</small>}
            </>
          );
          return onPick ? (
            <button key={item.key} type="button" className={cn('d-fig', nil && 'nil')} aria-pressed={picked === item.key}
              onClick={() => onPick(item.key)}>
              {body}
            </button>
          ) : <div key={item.key} className={nil ? 'nil' : undefined}>{body}</div>;
        })}
      </dl>
    </div>
  );
}
