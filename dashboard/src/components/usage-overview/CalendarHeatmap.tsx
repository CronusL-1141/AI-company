import { useLayoutEffect, useMemo, useRef } from 'react';
import { calendarLayout } from '@/lib/usageChart';
import { isWithin } from '@/lib/usageRange';
import { cn } from '@/lib/utils';
import { useChartTip, type TipContent } from './ChartTip';
import { useDayPicking, type DayPicker } from './useDayPicking';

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
const FADED = 0.25;

/** The colour of a shade, in the map and in its legend. */
export function shadeColor(shade: number): string {
  return `var(--heat-${shade})`;
}

/** A tip in one line, for a cell that is read out. */
function spoken({ title, rows, notes }: TipContent): string {
  return [title, ...rows.map(({ label, value }) => `${label} ${value}`), ...notes].join(', ');
}

/** One cell a day, one column a week, the last day at the right. With a `picker`, days are chosen on it. */
export function CalendarHeatmap({ cells, label, monthNames, weekdayNames, picker }: {
  cells: HeatmapCell[];
  label: string;
  monthNames: string[];
  /** Sunday first; only every other one is written. */
  weekdayNames: string[];
  picker?: DayPicker;
}) {
  const scroller = useRef<HTMLDivElement>(null);
  const { bind, show, hide, tip } = useChartTip();
  const { days, places, months } = useMemo(() => {
    const dates = cells.map((cell) => cell.day);
    return { days: dates, ...calendarLayout(dates) };
  }, [cells]);
  const width = LEFT + ((places.at(-1)?.column ?? 0) + 1) * PITCH;
  const picking = useDayPicking(picker, { days, places, corner: { left: LEFT, top: TOP }, pitch: PITCH, width }, { show, hide });

  // Too narrow for a year: the recent end is the one to see first.
  useLayoutEffect(() => {
    if (scroller.current) scroller.current.scrollLeft = scroller.current.scrollWidth;
  }, [cells.length]);

  const { lit, picked, option } = picking;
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
      className="transition-opacity"
      opacity={lit && !isWithin(cell.day, lit) ? FADED : 1}
      style={{ fill: shadeColor(cell.shade), ...(picked && isWithin(cell.day, picked) && { stroke: 'var(--foreground)', strokeWidth: 1.2 }) }}
      {...bind(cell.tip)}
      {...option?.(cell.day, spoken(cell.tip))}
    />
  )), [cells, places, bind, lit, picked, option]);

  return (
    <div ref={scroller} className="overflow-x-auto">
      <svg aria-label={label} viewBox={`0 0 ${width} ${TOP + 7 * PITCH}`}
        className={cn('w-full min-w-[900px]', picker && 'cursor-crosshair select-none')} {...picking.map}>
        <g className="fill-muted-foreground text-[10.5px]" aria-hidden="true">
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
