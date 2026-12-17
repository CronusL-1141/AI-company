import { useLayoutEffect, useMemo, useRef } from 'react';
import { calendarLayout } from '@/lib/usageChart';
import { useChartTip, type TipContent } from './ChartTip';

export interface HeatmapCell {
  day: string;
  /** 0 (nothing) to 4 (most). */
  shade: number;
  tip: TipContent;
}

const CELL = 15;
const PITCH = 19;
const LEFT = 30;
const TOP = 18;

/** The colour of a shade, in the map and in its legend. */
export function shadeColor(shade: number): string {
  return `var(--usage-shade-${shade})`;
}

/** One cell a day, one column a week, the last day at the right. */
export function CalendarHeatmap({ cells, label, monthNames, weekdayNames }: {
  cells: HeatmapCell[];
  label: string;
  monthNames: string[];
  /** Sunday first; only every other one is written. */
  weekdayNames: string[];
}) {
  const scroller = useRef<HTMLDivElement>(null);
  const { bind, tip } = useChartTip();
  const { places, months } = useMemo(() => calendarLayout(cells.map((cell) => cell.day)), [cells]);
  const width = LEFT + ((places.at(-1)?.column ?? 0) + 1) * PITCH;

  // Too narrow for a year: the recent end is the one to see first.
  useLayoutEffect(() => {
    if (scroller.current) scroller.current.scrollLeft = scroller.current.scrollWidth;
  }, [cells.length]);

  const grid = useMemo(() => cells.map((cell, index) => (
    <rect
      key={cell.day}
      data-day={cell.day}
      data-shade={cell.shade}
      x={LEFT + places[index].column * PITCH}
      y={TOP + places[index].row * PITCH}
      width={CELL}
      height={CELL}
      rx={3}
      style={{ fill: shadeColor(cell.shade) }}
      {...bind(cell.tip)}
    />
  )), [cells, places, bind]);

  return (
    <div ref={scroller} className="overflow-x-auto">
      <svg role="img" aria-label={label} viewBox={`0 0 ${width} ${TOP + 7 * PITCH}`} className="w-full min-w-[900px]">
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
