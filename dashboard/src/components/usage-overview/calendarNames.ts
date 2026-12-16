import type { Lang } from '@/i18n';
import { calendarDate } from '@/lib/datetime';

export interface CalendarNames {
  /** January first. */
  months: string[];
  /** Sunday first. */
  weekdays: string[];
  /** The weekday of a `YYYY-MM-DD`. */
  weekdayOf: (day: string) => string;
}

/** Month and weekday names in the page's language. */
export function calendarNames(lang: Lang): CalendarNames {
  const month = new Intl.DateTimeFormat(lang, { month: 'short', timeZone: 'UTC' });
  const weekday = new Intl.DateTimeFormat(lang, { weekday: 'short', timeZone: 'UTC' });
  const twoDigits = (value: number) => String(value).padStart(2, '0');
  return {
    months: Array.from({ length: 12 }, (_, index) => month.format(calendarDate(`2026-${twoDigits(index + 1)}-01`))),
    // 4 January 2026 was a Sunday.
    weekdays: Array.from({ length: 7 }, (_, index) => weekday.format(calendarDate(`2026-01-${twoDigits(index + 4)}`))),
    weekdayOf: (day) => weekday.format(calendarDate(day)),
  };
}
