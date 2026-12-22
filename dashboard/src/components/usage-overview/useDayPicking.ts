import { useCallback, useMemo, useRef, useState, type KeyboardEvent, type MouseEvent, type PointerEvent, type SVGProps } from 'react';
import { shiftDay } from '@/lib/datetime';
import { calendarDayAt, type CalendarPlace } from '@/lib/usageChart';
import { daysBetween, isWithin, pickable, type DayRange, type RecordedDays } from '@/lib/usageRange';
import type { TipContent } from './ChartTip';

/** Choosing days on the heatmap: which there are to choose, which are chosen, and what a choice does. */
export interface DayPicker {
  recorded: RecordedDays;
  /** The days the page counts, the others fade; null where nothing on the map is to fade. */
  lit: DayRange | null;
  /** The days picked, outlined and read out as selected; null while the page counts a preset. */
  picked: DayRange | null;
  /** What to say about days while they are drawn across. */
  tipOf: (days: DayRange) => TipContent;
  onPick: (days: DayRange) => void;
}

/** Where the days stand on the drawing, in its own units. */
interface MapLayout {
  days: string[];
  places: CalendarPlace[];
  corner: { left: number; top: number };
  pitch: number;
  width: number;
}

const dayOf = (cell: EventTarget) => (cell as Element).getAttribute('data-day');
const cellOf = (map: SVGSVGElement, day: string) => map.querySelector<SVGElement>(`[data-day="${day}"]`);

/** The day a point of the window is on, or the nearest one off the days. */
function dayUnder(
  { clientX, clientY, currentTarget }: MouseEvent<SVGSVGElement>, { days, places, corner, pitch, width }: MapLayout,
): { day: string; on: boolean } {
  const box = currentTarget.getBoundingClientRect();
  const units = width / box.width;
  const { index, on } = calendarDayAt(places, {
    column: ((clientX - box.left) * units - corner.left) / pitch,
    row: ((clientY - box.top) * units - corner.top) / pitch,
  });
  return { day: days[index], on };
}

/** The day a key leads to from another: along its week, to the same weekday of the next, or to either end. */
function dayTowards(key: string, from: string, { first, last }: DayRange): string | null {
  switch (key) {
    case 'ArrowUp': return shiftDay(from, -1);
    case 'ArrowDown': return shiftDay(from, 1);
    case 'ArrowLeft': return shiftDay(from, -7);
    case 'ArrowRight': return shiftDay(from, 7);
    case 'Home': return first;
    case 'End': return last;
    default: return null;
  }
}

/**
 * Picks days on the heatmap. A mouse takes one with a press and every day between two with a drag;
 * a finger takes one with a tap, as its drag scrolls the map; the arrow keys go from day to day and
 * Enter or the space bar takes one. Without a picker the map is a picture.
 */
export function useDayPicking(picker: DayPicker | undefined, layout: MapLayout, { show, hide }: {
  show: (content: TipContent, mark: Element) => void;
  hide: () => void;
}) {
  const { days } = layout;
  /** The days a drag began on and has come to. */
  const [drag, setDrag] = useState<{ from: string; to: string } | null>(null);
  const [focused, setFocused] = useState<string | null>(null);
  const pressedBy = useRef('');

  const recorded = picker?.recorded;
  /** What there is to pick on the map; the tab key stops at one day of it. */
  const offered = useMemo(() => recorded && pickable({ first: days[0], last: days[days.length - 1] }, recorded), [recorded, days]);
  const drawn = useMemo(() => drag && recorded && pickable(daysBetween(drag.from, drag.to), recorded), [drag, recorded]);
  const picked = drawn ?? picker?.picked ?? null;
  const stop = [focused, picker?.picked?.last].find((day) => day && offered && isWithin(day, offered)) ?? offered?.last;
  const option = useCallback((day: string, label: string): SVGProps<SVGRectElement> => ({
    role: 'option',
    'aria-label': label,
    'aria-selected': picked !== null && isWithin(day, picked),
    ...(offered && isWithin(day, offered) ? { tabIndex: day === stop ? 0 : -1 } : { 'aria-disabled': true }),
  }), [offered, picked, stop]);

  if (!picker) return { lit: null, picked: null, map: { role: 'img' } };

  const pick = (from: string, to: string) => {
    const between = pickable(daysBetween(from, to), picker.recorded);
    if (between) picker.onPick(between);
  };
  const tell = (map: SVGSVGElement, from: string, to: string) => {
    const between = pickable(daysBetween(from, to), picker.recorded);
    const mark = cellOf(map, to);
    if (between && mark) show(picker.tipOf(between), mark);
    else hide();
  };
  const letGo = () => {
    setDrag(null);
    hide();
  };
  const map: SVGProps<SVGSVGElement> = {
    role: 'listbox',
    'aria-multiselectable': true,
    onPointerDown: (event: PointerEvent<SVGSVGElement>) => {
      pressedBy.current = event.pointerType;
      const { day, on } = dayUnder(event, layout);
      if (!on || event.pointerType !== 'mouse' || event.button !== 0) return;
      event.currentTarget.setPointerCapture(event.pointerId);
      setDrag({ from: day, to: day });
      tell(event.currentTarget, day, day);
    },
    onPointerMove: (event) => {
      if (!drag) return;
      const { day } = dayUnder(event, layout);
      if (day !== drag.to) setDrag({ ...drag, to: day });
      tell(event.currentTarget, drag.from, day);
    },
    onPointerUp: (event) => {
      if (!drag) return;
      letGo();
      pick(drag.from, dayUnder(event, layout).day);
    },
    onPointerCancel: letGo,
    // A tap, or a press by a screen reader. A mouse has picked by now, as it was let go.
    onClick: (event) => {
      if (pressedBy.current === 'mouse' && event.detail > 0) return;
      const { day, on } = dayUnder(event, layout);
      const pressed = dayOf(event.target) ?? (on ? day : null);
      if (pressed) pick(pressed, pressed);
    },
    onFocus: (event) => setFocused(dayOf(event.target)),
    onKeyDown: (event: KeyboardEvent<SVGSVGElement>) => {
      const day = dayOf(event.target);
      if (!day || !offered) return;
      const next = dayTowards(event.key, day, offered);
      if (event.key === 'Enter' || event.key === ' ') pick(day, day);
      else if (next === null) return;
      else if (isWithin(next, offered)) cellOf(event.currentTarget, next)?.focus();
      event.preventDefault();
    },
  };
  return { lit: drawn ?? picker.lit, picked, option, map };
}
