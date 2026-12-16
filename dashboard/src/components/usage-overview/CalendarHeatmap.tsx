import { Fragment, useLayoutEffect, useMemo, useRef } from 'react';
import type { StepState } from '@/api/usageSeries';
import { calendarLayout } from '@/lib/usageChart';
import { useChartTip, type TipContent } from './ChartTip';
import { HatchPattern, useHatchId } from './HatchPattern';

export interface HeatmapCell {
  day: string;
  state: StepState;
  /** 0 (nothing) to 4 (most); null: used, but without a number in the measure shown. */
  shade: number | null;
  tip: TipContent;
}

const CELL = 15;
const PITCH = 19;
const LEFT = 30;
const TOP = 18;

/** How a state is drawn. Only measured and partly measured days carry a shade, the lowest under a Mark. */
function cellStyle(cell: Pick<HeatmapCell, 'state' | 'shade'>, hatch: string): React.CSSProperties {
  switch (cell.state) {
    case 'no_record':
      return { fill: 'none', stroke: 'var(--border)' };
    case 'unmeasured':
      return { fill: `url(#${hatch})` };
    case 'partial':
      return { fill: `var(--usage-shade-${cell.shade ?? 0})`, stroke: 'var(--muted-foreground)', strokeDasharray: '2 2' };
    case 'measured':
      return { fill: `var(--usage-shade-${cell.shade ?? 0})` };
  }
}

/** Usage without a number: the triangle that stands for it on every chart of the page. */
function Mark({ x, y }: { x: number; y: number }) {
  return (
    <path data-mark d={`M${x + CELL / 2} ${y + 4.5}l3.6 6.2h-7.2z`} fill="none" pointerEvents="none"
      style={{ stroke: 'var(--muted-foreground)' }} strokeLinejoin="round" />
  );
}

/** One cell a day, one column a week, the last day at the right. */
export function CalendarHeatmap({ cells, label, monthNames, weekdayNames }: {
  cells: HeatmapCell[];
  label: string;
  monthNames: string[];
  /** Sunday first; only every other one is written. */
  weekdayNames: string[];
}) {
  const hatch = useHatchId();
  const scroller = useRef<HTMLDivElement>(null);
  const { bind, tip } = useChartTip();
  const { places, months } = useMemo(() => calendarLayout(cells.map((cell) => cell.day)), [cells]);
  const width = LEFT + ((places.at(-1)?.column ?? 0) + 1) * PITCH;

  // Too narrow for a year: the recent end is the one to see first.
  useLayoutEffect(() => {
    if (scroller.current) scroller.current.scrollLeft = scroller.current.scrollWidth;
  }, [cells.length]);

  const grid = useMemo(() => cells.map((cell, index) => {
    const x = LEFT + places[index].column * PITCH;
    const y = TOP + places[index].row * PITCH;
    return (
      <Fragment key={cell.day}>
        <rect
          data-day={cell.day}
          data-state={cell.state}
          data-shade={cell.shade ?? 'none'}
          x={x}
          y={y}
          width={CELL}
          height={CELL}
          rx={3}
          pointerEvents="all"
          style={cellStyle(cell, hatch)}
          {...bind(cell.tip)}
        />
        {cell.shade === null && <Mark x={x} y={y} />}
      </Fragment>
    );
  }), [cells, places, hatch, bind]);

  return (
    <div ref={scroller} className="overflow-x-auto">
      <svg role="img" aria-label={label} viewBox={`0 0 ${width} ${TOP + 7 * PITCH}`} className="w-full min-w-[900px]">
        <HatchPattern id={hatch} />
        <g className="fill-muted-foreground text-[10.5px]">
          {months.map(({ column, month }) => (
            <text key={column} x={LEFT + column * PITCH} y={11}>{monthNames[month]}</text>
          ))}
          {weekdayNames.map((name, row) => row % 2 === 1 && (
            <text key={name} x={0} y={TOP + row * PITCH + 11}>{name}</text>
          ))}
        </g>
        {grid}
      </svg>
      {tip}
    </div>
  );
}

/** A single cell as it looks in the map, for its legend. */
export function HeatmapSwatch({ state, shade = 0 }: { state: StepState; shade?: number | null }) {
  const hatch = useHatchId();
  return (
    <svg viewBox="0 0 17 17" className="inline-block size-[13px]" aria-hidden>
      {state === 'unmeasured' && <HatchPattern id={hatch} />}
      <rect x={1} y={1} width={CELL} height={CELL} rx={3} style={cellStyle({ state, shade }, hatch)} />
      {shade === null && <Mark x={1} y={1} />}
    </svg>
  );
}
