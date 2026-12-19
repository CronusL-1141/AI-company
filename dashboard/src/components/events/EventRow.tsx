import { useState } from 'react';
import { NodeBadge } from '@/components/sync/NodeBadge';
import type { Event } from '@/types';
import { useT, type Translations } from '@/i18n';
import { formatDateTime, formatTime } from '@/lib/datetime';
import { categoryTag, OTHER_TAG } from '@/lib/seriesColours';
import { cn } from '@/lib/utils';

type Texts = Translations['events'];

const FAMILY_TAG: Record<string, string> = {
  team: categoryTag(7),
  agent: categoryTag(1),
  task: categoryTag(6),
  cc: categoryTag(2),
  system: OTHER_TAG,
};

/** The fields of an event's record that say what happened, in the order a person reads them. */
const TEXT_FIELDS = ['title', 'summary', 'question', 'message', 'content', 'tool_input_summary', 'error', 'reason', 'topic'];
const WHO_FIELDS = ['agent_name', 'sender', 'name', 'leader'];
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-/i;

const family = (type: string) => type.split('.')[0];

/** An event type as people say it; a type this page does not know keeps its own name. */
export function eventTypeName(t: Texts, type: string): string {
  return t.types[type as keyof Texts['types']] ?? type;
}

function firstText(data: Record<string, unknown>, fields: string[]): string {
  for (const field of fields) {
    const value = data[field];
    if (typeof value === 'string' && value.trim()) return value.trim();
  }
  return '';
}

/** What an event says happened: the tool it is about, and its first line of text (a status change otherwise). */
function eventLine(data: Record<string, unknown> | null | undefined): { tool: string; text: string; who: string } {
  if (!data) return { tool: '', text: '', who: '' };
  const status = typeof data.new_status === 'string'
    ? [data.old_status, data.new_status].filter((part) => typeof part === 'string' && part).join(' → ')
    : typeof data.status === 'string' ? data.status : '';
  const text = firstText(data, TEXT_FIELDS);
  return {
    tool: typeof data.tool_name === 'string' ? data.tool_name : '',
    text: [text, status].filter(Boolean).join(' · '),
    who: firstText(data, WHO_FIELDS),
  };
}

/** Where an event came from in short: "会话 d0a4ae56" for "session:d0a4ae56-…"; the whole on hover. */
function sourceShort(t: Texts, source: string): string {
  const at = source.indexOf(':');
  const kind = source.slice(0, at);
  const name = t.sources[kind as keyof Texts['sources']];
  if (at < 0 || !name) return source;
  const id = source.slice(at + 1);
  return `${name} ${UUID.test(id) ? id.slice(0, 8) : id.split('/').pop()}`;
}

/** One event as a row: when, what kind, what it says and who; its whole record unfolds under it. */
export function EventRow({ event, fresh = false }: { event: Event; fresh?: boolean }) {
  const t = useT().events;
  const [open, setOpen] = useState(false);
  const line = eventLine(event.data);
  const from = sourceShort(t, event.source);
  return (
    <li className={cn('d-ev', fresh && 'fresh')}>
      <button type="button" className="d-row" data-event-row aria-expanded={open} onClick={() => setOpen(!open)}>
        <time className="num" title={formatDateTime(event.timestamp)}>{formatTime(event.timestamp)}</time>
        <span className={cn('d-tag', FAMILY_TAG[family(event.type)] ?? OTHER_TAG)} title={event.type}>{eventTypeName(t, event.type)}</span>
        <span className="d-what cut">
          {line.tool && <code>{line.tool}</code>}
          {line.text}
        </span>
        <span className="lead end" title={event.source}>{[line.who, from].filter(Boolean).join(' · ')}</span>
        {event.origin_node !== undefined && <NodeBadge origin={event.origin_node} />}
      </button>
      {open && (
        <pre className="d-raw" aria-label={t.raw}>{`${event.type}\n${event.source}\n\n${JSON.stringify(event.data, null, 2)}`}</pre>
      )}
    </li>
  );
}
