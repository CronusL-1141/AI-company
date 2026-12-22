import type { Translations } from '@/i18n';
import { dayCount, isOneDay, type DayRange, type RecordedDays, type UsageRange } from '@/lib/usageRange';
import type { CalendarNames } from './calendarNames';

/** Days as they are read: one with its weekday, more from the first to the last. */
export function daysText(days: DayRange, t: Translations, names: CalendarNames): string {
  return isOneDay(days) ? `${days.first} ${names.weekdayOf(days.first)}` : t.usageOverview.stretch(days.first, days.last);
}

/** The same with how many they are, where that is not plain. */
export function countedDaysText(days: DayRange, t: Translations, names: CalendarNames): string {
  const text = daysText(days, t, names);
  return isOneDay(days) ? text : `${text} · ${t.usageOverview.days(dayCount(days))}`;
}

/** What a range is called above its numbers. */
export function rangeName(range: UsageRange, recorded: RecordedDays, t: Translations, names: CalendarNames): string {
  if (typeof range !== 'string') return daysText(range, t, names);
  const text = t.usageOverview;
  return range === 'all' && recorded.first !== null ? text.allSince(recorded.first) : text.rangeNames[range];
}
