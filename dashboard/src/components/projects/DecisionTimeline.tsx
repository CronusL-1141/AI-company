import { useMemo, useState } from 'react';
import { CheckSquare, MessageCircle, Star, User } from 'lucide-react';
import { Skeleton } from '@/components/ui/skeleton';
import { FoldBox } from '@/components/desk/Fold';
import { useDecisions, type DecisionEvent } from '@/api/decisions';
import { useT, type Translations } from '@/i18n';
import { formatTime, serverTimeMs } from '@/lib/datetime';
import { cn } from '@/lib/utils';

type Texts = Translations['projectDetail']['decision'];

// Icon component per event category
function TimelineIcon({ type }: { type: string }) {
  const t = type.toLowerCase();
  if (t.includes('meeting')) return <MessageCircle aria-hidden="true" />;
  if (t.includes('task')) return <CheckSquare aria-hidden="true" />;
  if (t.includes('decision')) return <Star aria-hidden="true" />;
  return <User aria-hidden="true" />;
}

// The node's tint: failures in the danger tone, the rest one series colour per kind.
function timelineDotClass(type: string): string {
  const t = type.toLowerCase();
  if (t.includes('critical') || t.includes('failed') || t.includes('error')) return 'bg-destructive-soft text-destructive-ink';
  if (t.includes('decision') || t.includes('high')) return 'bg-series-2-soft text-foreground';
  if (t.includes('task') || t.includes('meeting')) return 'bg-series-1-soft text-foreground';
  if (t.includes('agent') || t.includes('team')) return 'bg-series-6-soft text-foreground';
  return 'bg-muted text-muted-foreground';
}

const text = (value: unknown, fallback = '-') => (value === undefined || value === null || value === '' ? fallback : String(value));

/** What happened, in the reader's words: the kind of event and what it was about. */
export function timelineNodeLabel(event: DecisionEvent, t: Texts): string {
  const type = event.type.toLowerCase();
  const d = event.data;
  if (type.includes('agent.created') || type.includes('agent_created')) return t.agentCreated(text(d.name ?? d.agent_name, event.source));
  if (type.includes('task.status_changed') || type.includes('task_status_changed')) {
    const status = text(d.new_status ?? d.status, '');
    return status ? t.taskStatus(status, text(d.title ?? d.task_title)) : t.taskChanged(text(d.title ?? d.task_title));
  }
  if (type.includes('task.assigned') || type.includes('task_assigned')) return t.taskAssigned(text(d.title ?? d.task_title));
  if (type.includes('meeting.concluded') || type.includes('meeting_concluded')) return t.meetingConcluded(text(d.topic ?? d.meeting_topic));
  if (type.includes('meeting')) return t.meeting(text(d.topic ?? d.meeting_topic));
  if (type.includes('decision.logged') || type.includes('decision_logged')) return t.decision(text(d.title ?? d.summary ?? d.content, event.source));
  if (type.includes('team.created') || type.includes('team_created')) return t.teamCreated(text(d.name ?? d.team_name, event.source));
  return `${event.type}: ${event.source}`;
}

function timelineNodeDetail(event: DecisionEvent, t: Texts): string | null {
  const type = event.type.toLowerCase();
  const d = event.data;
  if (type.includes('agent')) return d.role ? t.role(String(d.role)) : null;
  if (type.includes('task')) {
    const parts = [d.assigned_to && t.assignedTo(String(d.assigned_to)), d.priority && t.priority(String(d.priority))].filter(Boolean);
    return parts.length ? parts.join(' · ') : null;
  }
  if (type.includes('meeting')) {
    const parts = d.participants;
    return parts && Array.isArray(parts) ? t.participants((parts as string[]).join(', ')) : null;
  }
  if (type.includes('decision')) return d.rationale ? String(d.rationale) : d.content ? String(d.content) : null;
  return null;
}

function TimelineRow({ event, t }: { event: DecisionEvent; t: Texts }) {
  const [open, setOpen] = useState(false);
  const detail = timelineNodeDetail(event, t);
  const more = Boolean(detail) || Object.keys(event.data).length > 0;
  const label = timelineNodeLabel(event, t);
  return (
    <li>
      <button type="button" className="d-row d-dec" aria-expanded={more ? open : undefined}
        onClick={() => more && setOpen(!open)} title={`${label}\n${event.source}`}>
        <span className={cn('d-dec-ic', timelineDotClass(event.type))}><TimelineIcon type={event.type} /></span>
        <time className="num lead" dateTime={event.timestamp}>{formatTime(event.timestamp, { hour: '2-digit', minute: '2-digit', hour12: false })}</time>
        {/* Where it came from is a record's id: on hover, not in the row. */}
        <strong className="cut d-what">{label}</strong>
      </button>
      {open && (
        <div className="d-dec-body">
          {detail && <p>{detail}</p>}
          <FoldBox label={t.raw}><pre className="d-fold-body">{JSON.stringify(event.data, null, 2)}</pre></FoldBox>
        </div>
      )}
    </li>
  );
}

/** A team's decisions and the events around them, newest first, read when the fold opens. */
export function DecisionTimeline({ teamId }: { teamId: string }) {
  const all = useT();
  const { data, isLoading } = useDecisions(teamId);
  const events = useMemo(
    () => [...(data?.data ?? [])].sort((a, b) => serverTimeMs(b.timestamp) - serverTimeMs(a.timestamp)),
    [data],
  );
  if (isLoading) return <div className="d-team-log"><Skeleton className="h-16 w-full" /></div>;
  if (events.length === 0) return <p className="d-none">{data ? all.projectDetail.noDecisionsYet : all.common.notLoaded}</p>;
  return (
    <ol className="d-rows d-team-log" aria-label={all.projectDetail.decisionTimeline}>
      {events.map((event) => <TimelineRow key={event.id} event={event} t={all.projectDetail.decision} />)}
    </ol>
  );
}
