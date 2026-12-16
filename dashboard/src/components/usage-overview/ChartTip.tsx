import { useCallback, useState, type PointerEvent } from 'react';
import { FigureList, type Figure } from './FigureList';

/** What the pointer is on: a heading, the numbers in it, and what to know about them. */
export interface TipContent {
  title: string;
  rows: Figure[];
  notes: string[];
}

const WIDTH = 280;
const HEIGHT = 180;

/** One floating tip for a chart: `bind(content)` goes on each mark, `tip` beside the chart. */
export function useChartTip() {
  const [at, setAt] = useState<{ content: TipContent; x: number; y: number } | null>(null);
  const bind = useCallback((content: TipContent) => ({
    onPointerMove: (event: PointerEvent) => setAt({ content, x: event.clientX, y: event.clientY }),
    onPointerLeave: () => setAt(null),
  }), []);
  return { bind, tip: at && <ChartTip {...at} /> };
}

function ChartTip({ content, x, y }: { content: TipContent; x: number; y: number }) {
  const below = y + HEIGHT < window.innerHeight;
  return (
    <div
      role="tooltip"
      className="pointer-events-none fixed z-50 w-max space-y-1 rounded-md bg-foreground px-3 py-2 text-xs text-background shadow-md"
      style={{
        maxWidth: WIDTH,
        left: Math.max(8, Math.min(x + 12, window.innerWidth - WIDTH - 8)),
        ...(below ? { top: y + 14 } : { bottom: window.innerHeight - y + 10 }),
      }}
    >
      <p className="font-medium tabular-nums">{content.title}</p>
      {content.rows.length > 0 && <FigureList figures={content.rows} />}
      {content.notes.map((note) => <p key={note} className="opacity-80">{note}</p>)}
    </div>
  );
}
