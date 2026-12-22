// The time the usage page counts: a preset, which ends now, or the days somebody picked. How it is
// written in the address, which days it covers and in what steps it is drawn. Every day is the
// service's own (`YYYY-MM-DD`), today too: the browser's calendar may be another one.
import { daysFromTo, shiftDay } from './datetime';

/** Consecutive days, both ends included. */
export interface DayRange {
  first: string;
  last: string;
}

export const RANGE_PRESETS = ['24h', '7d', '30d', '1y', 'all'] as const;
export type RangePreset = (typeof RANGE_PRESETS)[number];
export type UsageRange = RangePreset | DayRange;

export const DEFAULT_RANGE: RangePreset = '30d';

/** The days that can be picked: from the first record (null before there is any) to the service's today. */
export interface RecordedDays {
  first: string | null;
  today: string;
}

/** The size of a step of the trend; a week is one column of the heatmap, Sunday to Saturday. */
export type StepUnit = 'hour' | 'day' | 'week';

/** Up to about two months are drawn by the day. */
const MOST_DAYS_DRAWN = 62;

const isDay = (text: string) => shiftDay(text, 0) === text;

/** The range an address asks for; the default where it names none that exists. */
export function readRange(text: string): UsageRange {
  const preset = RANGE_PRESETS.find((each) => each === text);
  if (preset) return preset;
  const [, first, last] = /^(\d{4}-\d{2}-\d{2})\.\.(\d{4}-\d{2}-\d{2})$/.exec(text) ?? [];
  return first && isDay(first) && isDay(last) && first <= last ? { first, last } : DEFAULT_RANGE;
}

/** The range as the address has it; nothing for the default. */
export function writeRange(range: UsageRange): string {
  if (typeof range !== 'string') return `${range.first}..${range.last}`;
  return range === DEFAULT_RANGE ? '' : range;
}

/** The days between two, whichever was picked first. */
export function daysBetween(one: string, other: string): DayRange {
  return one <= other ? { first: one, last: other } : { first: other, last: one };
}

export function dayCount({ first, last }: DayRange): number {
  return daysFromTo(first, last);
}

export function isOneDay({ first, last }: DayRange): boolean {
  return first === last;
}

export function isWithin(day: string, { first, last }: DayRange): boolean {
  return first <= day && day <= last;
}

/** What of these days can be picked; null where nothing can. */
export function pickable(days: DayRange, recorded: RecordedDays): DayRange | null {
  if (recorded.first === null || days.last < recorded.first || days.first > recorded.today) return null;
  return {
    first: days.first < recorded.first ? recorded.first : days.first,
    last: days.last > recorded.today ? recorded.today : days.last,
  };
}

/** The range that is shown for the one asked for. An old address may start before the first record; one to come is nobody's. */
export function settledRange(range: UsageRange, recorded: RecordedDays): UsageRange {
  if (typeof range === 'string') return range;
  if (range.last > recorded.today) return DEFAULT_RANGE;
  return pickable(range, recorded) ?? DEFAULT_RANGE;
}

export function daysOf(range: UsageRange, { first, today }: RecordedDays): DayRange {
  switch (range) {
    case '24h': return { first: shiftDay(today, -1), last: today };
    case '7d': return { first: shiftDay(today, -6), last: today };
    case '30d': return { first: shiftDay(today, -29), last: today };
    case '1y': return { first: shiftDay(today, -364), last: today };
    case 'all': return { first: first ?? today, last: today };
    default: return range;
  }
}

export function stepUnit(range: UsageRange, days: DayRange): StepUnit {
  if (range === '24h' || isOneDay(days)) return 'hour';
  return dayCount(days) <= MOST_DAYS_DRAWN ? 'day' : 'week';
}
