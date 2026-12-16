import { useLayoutEffect, useRef, useState } from 'react';
import { axisValues } from '@/lib/usageChart';
import { useChartTip, type TipContent } from './ChartTip';
import { HatchPattern, useHatchId } from './HatchPattern';

export interface ChartColumn {
  key: string;
  /** Under the column; empty where the axis skips one. */
  label: string;
  /** From the bottom up; `text` is the amount in full, or why there is none. */
  parts: { key: string; color: string; amount: number; text: string; faded: boolean }[];
  /** `none`: active without a number, drawn as a striped stub; `part`: the number is not all of it. */
  known: 'all' | 'part' | 'none';
  /** Some of its usage has no number in this measure: a triangle on top, and no height for it. */
  leavesOut: boolean;
  tip: TipContent;
}

const HEIGHT = 210;
const TOP = 16;
const BOTTOM = 22;
const LEFT = 52;
const RIGHT = 4;
const PLOT = HEIGHT - TOP - BOTTOM;
const STUB = 46;
const GAP = 2;

/** Columns stacked from zero on one axis. Drawn at the size it is shown, so text keeps its size on any screen. */
export function StackedColumns({ columns, format, label }: {
  columns: ChartColumn[];
  format: (amount: number) => string;
  label: string;
}) {
  const hatch = useHatchId();
  const { bind, tip } = useChartTip();
  const box = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(520);
  useLayoutEffect(() => {
    const element = box.current;
    if (!element) return;
    const observer = new ResizeObserver(() => setWidth(element.clientWidth));
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  const axis = axisValues(columns.map((column) => column.parts.reduce((sum, part) => sum + part.amount, 0)));
  const height = (amount: number) => (amount / axis[axis.length - 1]) * PLOT;
  const floor = TOP + PLOT;
  const band = (width - LEFT - RIGHT) / columns.length;
  const bar = Math.min(24, band * 0.62);

  return (
    <div ref={box}>
      <svg role="img" aria-label={label} width={width} height={HEIGHT} className="block max-w-full">
        <HatchPattern id={hatch} />
        {axis.map((amount, line) => (
          <g key={amount}>
            <line x1={LEFT} x2={width - RIGHT} y1={floor - height(amount)} y2={floor - height(amount)}
              style={{ stroke: line === 0 ? 'var(--usage-hatch)' : 'var(--border)' }} />
            <text x={LEFT - 6} y={floor - height(amount) + 3.5} textAnchor="end"
              className="fill-muted-foreground text-[10.5px] tabular-nums">{format(amount)}</text>
          </g>
        ))}
        {columns.map((column, index) => {
          const x = LEFT + band * index + (band - bar) / 2;
          return (
            <g key={column.key} data-step={column.key} data-known={column.known} {...bind(column.tip)}>
              <rect x={LEFT + band * index} y={TOP} width={band} height={PLOT} fill="transparent" />
              {column.known === 'none'
                ? <rect x={x} y={floor - STUB} width={bar} height={STUB} rx={2} fill={`url(#${hatch})`} />
                : <Stack column={column} x={x} width={bar} floor={floor} height={height} />}
              <text x={x + bar / 2} y={HEIGHT - 6} textAnchor="middle"
                className="fill-muted-foreground text-[10.5px] tabular-nums">{column.label}</text>
            </g>
          );
        })}
      </svg>
      {tip}
    </div>
  );
}

function Stack({ column, x, width, floor, height }: {
  column: ChartColumn;
  x: number;
  width: number;
  floor: number;
  height: (amount: number) => number;
}) {
  const marks: { key: string; color: string; faded: boolean; top: number; size: number }[] = [];
  let top = floor;
  for (const { key, color, faded, amount } of column.parts) {
    if (amount <= 0) continue;
    const size = height(amount);
    top -= size;
    marks.push({ key, color, faded, top, size });
  }
  return (
    <>
      {marks.map((mark) => (
        <rect key={mark.key} x={x} y={Math.min(mark.top + GAP / 2, floor - 1)} width={width} height={Math.max(mark.size - GAP, 1)} rx={2}
          style={{ fill: mark.color }} opacity={mark.faded ? 0.2 : 1} />
      ))}
      {column.known === 'part' && (
        <rect x={x - 2} y={top - 2} width={width + 4} height={floor - top + 2} rx={3} fill="none"
          style={{ stroke: 'var(--muted-foreground)', strokeDasharray: '2 2' }} />
      )}
      {column.leavesOut && (
        <text x={x + width / 2} y={top - 5} textAnchor="middle" className="fill-muted-foreground text-[10px]">△</text>
      )}
    </>
  );
}
