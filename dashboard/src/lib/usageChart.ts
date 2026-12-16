// The arithmetic of the usage charts: shades, axes, streaks and the calendar grid.
// Plain numbers and dates in, plain numbers out; what they measure is the caller's.
import { calendarDate } from '@/lib/datetime';

/** The three limits that part the amounts above zero into quarters, by rank: one extreme day leaves the rest apart. */
export function quartiles(amounts: number[]): number[] {
  const ranked = amounts.filter((amount) => amount > 0).sort((a, b) => a - b);
  return ranked.length === 0 ? [] : [1, 2, 3].map((quarter) => ranked[Math.ceil((ranked.length * quarter) / 4) - 1]);
}

/** 0 for nothing, else 1 (lowest quarter) to 4. */
export function shadeOf(amount: number, limits: number[]): number {
  return amount > 0 ? 1 + limits.filter((limit) => amount > limit).length : 0;
}

/** Five axis values from 0 to just above the largest amount, in steps of 1, 2, 2.5 or 5 by a power of ten. */
export function axisValues(amounts: number[]): number[] {
  const largest = Math.max(0, ...amounts);
  // Amounts that only come whole get whole steps.
  const least = amounts.every(Number.isInteger) ? 1 : 0;
  const power = 10 ** Math.floor(Math.log10(largest / 4 || 1));
  const step = [1, 2, 2.5, 5, 10, 20].map((factor) => factor * power)
    .find((size) => size * 4 >= largest && size >= least && (least === 0 || Number.isInteger(size))) ?? 1;
  return [0, 1, 2, 3, 4].map((line) => line * step);
}

/** Consecutive active days: the run up to today, and the longest. A last day without activity yet does not end the run. */
export function streaks(active: boolean[]): { current: number; longest: number } {
  const runs: number[] = [];
  let run = 0;
  for (const day of active) {
    run = day ? run + 1 : 0;
    runs.push(run);
  }
  return { current: runs.at(-1) || runs.at(-2) || 0, longest: Math.max(0, ...runs) };
}

/** Where a day stands in a calendar of one week per column, Sunday on top. */
export interface CalendarPlace {
  column: number;
  row: number;
}

/** Consecutive days laid out by week, and the column each month starts in (the first with its first Sunday). */
export function calendarLayout(days: string[]): { places: CalendarPlace[]; months: { column: number; month: number }[] } {
  if (days.length === 0) return { places: [], months: [] };
  const lead = calendarDate(days[0]).getUTCDay();
  const places = days.map((_, index) => ({ column: Math.floor((index + lead) / 7), row: (index + lead) % 7 }));
  const months = days.flatMap((day, index) => {
    const date = calendarDate(day);
    return places[index].row === 0 && date.getUTCDate() <= 7
      ? [{ column: places[index].column, month: date.getUTCMonth() }] : [];
  });
  return { places, months };
}
