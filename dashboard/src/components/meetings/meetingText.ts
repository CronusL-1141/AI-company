import type { Translations } from '@/i18n';
import { serverTimeMs } from '@/lib/datetime';

/** A meeting's name: the first line of its topic (a meeting started here puts the agenda after it). */
export function meetingTitle(topic: string): string {
  return topic.split('\n').find((line) => line.trim())?.trim() ?? topic;
}

/** What the topic says after its first line: the agenda, or a long topic's rest. */
export function meetingAgenda(topic: string): string {
  const title = meetingTitle(topic);
  return topic.slice(topic.indexOf(title) + title.length).trim();
}

/** How long a meeting ran, or has been running. */
export function meetingDuration(t: Translations['meetings'], start: string, end: string | null): string {
  const minutes = Math.floor(((end ? serverTimeMs(end) : Date.now()) - serverTimeMs(start)) / 60_000);
  const hours = Math.floor(minutes / 60);
  if (hours > 0) return t.durationHoursMinutes(hours, minutes % 60);
  if (minutes > 0) return t.durationMinutes(minutes);
  return t.durationJustStarted;
}
