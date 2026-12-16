import { useCallback, useLayoutEffect, useRef, useState, type PointerEvent } from 'react';
import { placeBeside, type Box } from '@/lib/usageChart';
import { FigureList, type Figure } from './FigureList';

/** What the pointer is on: a heading, the numbers in it, and what to know about them. */
export interface TipContent {
  title: string;
  rows: Figure[];
  notes: string[];
}

/** One floating tip for a chart: `bind(content)` goes on each mark, `tip` beside the chart. */
export function useChartTip() {
  const [at, setAt] = useState<{ content: TipContent; mark: Box } | null>(null);
  const bind = useCallback((content: TipContent) => ({
    onPointerEnter: (event: PointerEvent) => setAt({ content, mark: event.currentTarget.getBoundingClientRect() }),
    onPointerLeave: () => setAt(null),
  }), []);
  return { bind, tip: at && <ChartTip {...at} /> };
}

/** Beside its mark, wherever that leaves it whole: placed once its own size is known. */
function ChartTip({ content, mark }: { content: TipContent; mark: Box }) {
  const box = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const tip = box.current;
    if (!tip) return;
    const { left, top } = placeBeside(mark, tip.getBoundingClientRect(), { width: window.innerWidth, height: window.innerHeight });
    tip.style.left = `${left}px`;
    tip.style.top = `${top}px`;
  }, [content, mark]);
  return (
    <div
      ref={box}
      role="tooltip"
      className="pointer-events-none fixed top-0 left-0 z-50 w-max max-w-[280px] space-y-1 rounded-md bg-foreground px-3 py-2 text-xs text-background shadow-md"
    >
      <p className="font-medium tabular-nums">{content.title}</p>
      {content.rows.length > 0 && <FigureList figures={content.rows} />}
      {content.notes.map((note) => <p key={note} className="opacity-80">{note}</p>)}
    </div>
  );
}
