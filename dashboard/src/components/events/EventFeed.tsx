import { useMemo, useRef, useState } from 'react';
import { Search } from 'lucide-react';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { LoadingRows } from '@/components/desk/LoadingRows';
import { useAddressParam } from '@/hooks/useAddressParam';
import { EventRow, eventTypeName } from '@/components/events/EventRow';
import { useEvents } from '@/api/events';
import { EVERY_NODE, originParam } from '@/lib/nodes';
import { useNodeFilter } from '@/stores/nodeFilter';
import { useWSStore } from '@/stores/websocket';
import { useT, type Translations } from '@/i18n';
import type { Event } from '@/types';
import { serverTimeMs } from '@/lib/datetime';

const ALL = '__all__';
const PAGE = 50;
/** The service lists at most this many (GET /api/events, limit le=200). */
const MOST = 200;
/** How long typing rests before the source filter goes to the service. */
const SETTLE_MS = 250;
// decision.* and session.* are the two families of observed events (rulings, compactions); without
// them in the list they could only be found under "every type".
const FAMILIES = ['team', 'agent', 'task', 'cc', 'decision', 'session', 'workflow', 'system'] as const;

type Shown = Event & { fresh?: boolean };

/** What a type filter asks the service: a family by its prefix, one exact type (`cc.tool_failed`) as it is. */
function typeQuery(type: string) {
  if (!type) return {};
  return type.includes('.') ? { type } : { type_prefix: `${type}.` };
}

/** Whether a pushed event passes the filters the stored ones were asked with. */
function passes(event: Event, type: string, source: string): boolean {
  if (type && !(type.includes('.') ? event.type === type : event.type.startsWith(`${type}.`))) return false;
  return !source || event.source.includes(source);
}

/**
 * Pushed and stored events as one list, newest first, cut to `limit`. A pushed event has no id and
 * its source is its channel: the same event from the API is known by its time and type.
 */
function merged(stored: Event[], pushed: { type: string; source: string; data: Record<string, unknown>; timestamp: string }[],
  type: string, source: string, limit: number): Shown[] {
  const sameEvent = (event: Event) => `${serverTimeMs(event.timestamp)} ${event.type}`;
  const known = new Set(stored.map(sameEvent));
  const seen = new Set<string>();
  const fresh: Shown[] = [];
  for (const push of pushed) {
    const event: Shown = { id: push.timestamp + push.type + push.source, ...push, fresh: true };
    if (!passes(event, type, source) || seen.has(event.id) || known.has(sameEvent(event))) continue;
    seen.add(event.id);
    fresh.push(event);
  }
  // A pushed event the store does not have can be older than stored ones.
  return [...fresh, ...stored].sort((a, b) => serverTimeMs(b.timestamp) - serverTimeMs(a.timestamp)).slice(0, limit);
}

function TypeFilter({ value, onChange, t }: { value: string; onChange: (type: string) => void; t: Translations['events'] }) {
  const name = (type: string) => (type.includes('.') ? eventTypeName(t, type) : t.families[type as keyof typeof t.families] ?? type);
  return (
    <Select value={value || ALL} onValueChange={(next) => onChange(!next || next === ALL ? '' : next)}>
      <SelectTrigger size="sm" aria-label={t.allTypes}>
        <SelectValue>{(shown: string) => (shown === ALL ? t.allTypes : name(shown))}</SelectValue>
      </SelectTrigger>
      <SelectContent>
        <SelectItem value={ALL}>{t.allTypes}</SelectItem>
        {FAMILIES.map((type) => <SelectItem key={type} value={type}>{name(type)}</SelectItem>)}
        {/* An exact type comes from a link: offered by its name. */}
        {value.includes('.') && <SelectItem value={value}>{name(value)}</SelectItem>}
      </SelectContent>
    </Select>
  );
}

/**
 * The bottom of the activity page: what just happened in the project the page is on, newest first,
 * pushed ones as they come. The type is in the address; a row unfolds its whole record.
 */
export function EventFeed({ projectId }: { projectId: string | undefined }) {
  const t = useT().events;
  const [type, setType] = useAddressParam('type');
  const [typed, setTyped] = useState('');
  const [source, setSource] = useState('');
  const settle = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [limit, setLimit] = useState(PAGE);
  const { connected, events: pushed } = useWSStore();
  const node = useNodeFilter((state) => state.node);
  const { data, isLoading, error } = useEvents({
    ...typeQuery(type), source: source || undefined, limit, project_id: projectId, ...originParam(node),
    tool_calls: true,
  });
  const stored = useMemo(() => data?.data ?? [], [data?.data]);
  // A pushed event names no machine, and its project only now and then (a status change names its
  // task alone): narrowed to either, the list is the service's answer only, read again as the events
  // and activity tables are written (refreshRules.ts; tool calls are listed from the activity table). Every project on every machine also shows pushes as they come.
  const live = node === EVERY_NODE && !projectId;
  const events = useMemo(() => merged(stored, live ? pushed : [], type, source, limit),
    [stored, pushed, live, type, source, limit]);

  const typeSource = (value: string) => {
    setTyped(value);
    if (settle.current) clearTimeout(settle.current);
    settle.current = setTimeout(() => setSource(value.trim()), SETTLE_MS);
  };

  return (
    <section className="d-panel d-evlist" aria-labelledby="activity-events">
      <div className="d-bar">
        <h2 id="activity-events" className="d-head">{t.listLabel}</h2>
        <TypeFilter value={type} onChange={setType} t={t} />
        <label className="d-search">
          <Search aria-hidden="true" />
          <input type="search" value={typed} placeholder={t.searchSource} aria-label={t.searchSource}
            onChange={(event) => typeSource(event.target.value)} />
        </label>
        <span className="d-meta num end">
          <span>{t.count(events.length)}</span>
          {connected ? <span className="d-tag ok">{t.live}</span> : <span className="d-tag bad">{t.offline}</span>}
        </span>
      </div>
      {isLoading && <LoadingRows count={5} height="h-8" />}
      {error && <p role="alert" className="d-trouble inline">{t.loadFailed(error.message)}</p>}
      {!isLoading && !error && events.length === 0 && <p className="d-none">{t.noEvents}</p>}
      {events.length > 0 && (
        <ol className="d-rows">
          {events.map((event) => <EventRow key={event.id} event={event} fresh={event.fresh} />)}
        </ol>
      )}
      {!error && stored.length >= limit && limit < MOST && (
        <button type="button" className="d-btn" onClick={() => setLimit((n) => Math.min(n + PAGE, MOST))}>{t.earlier}</button>
      )}
    </section>
  );
}
