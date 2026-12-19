import type { Translations } from '@/i18n';
import { serverTimeMs } from '@/lib/datetime';
import type { Meeting } from '@/types';

/** What a meeting is to settle, as it was started with it ('' without one). */
export function meetingAgenda(meeting: Pick<Meeting, 'meta_json'>): string {
  const agenda = meeting.meta_json?.agenda;
  return typeof agenda === 'string' ? agenda.trim() : '';
}

/** How long a meeting ran, or has been running. */
export function meetingDuration(t: Translations['meetings'], start: string, end: string | null): string {
  const minutes = Math.floor(((end ? serverTimeMs(end) : Date.now()) - serverTimeMs(start)) / 60_000);
  const hours = Math.floor(minutes / 60);
  if (hours > 0) return t.durationHoursMinutes(hours, minutes % 60);
  if (minutes > 0) return t.durationMinutes(minutes);
  return t.durationJustStarted;
}
