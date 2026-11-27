import { useMemo, useState } from 'react';
import { CheckSquare, ChevronDown, ChevronRight, GitBranch, MessageCircle, Star, User } from 'lucide-react';
import { Skeleton } from '@/components/ui/skeleton';
import { useDecisions } from '@/api/decisions';
import { useEvents } from '@/api/events';
import { useT } from '@/i18n';
import { formatTime, serverTimeMs } from '@/lib/datetime';

/* ── Decision Timeline ── */

// Unified event type merging legacy DecisionEvent and new Event shapes
type TimelineEvent = {
  id: string;
  type: string;
  source: string;
  data: Record<string, unknown>;
  timestamp: string;
};

// Icon component per event category
function TimelineIcon({ type }: { type: string }) {
  const t = type.toLowerCase();
  if (t.includes('meeting')) return <MessageCircle className="h-3.5 w-3.5" />;
  if (t.includes('task')) return <CheckSquare className="h-3.5 w-3.5" />;
  if (t.includes('decision')) return <Star className="h-3.5 w-3.5" />;
  return <User className="h-3.5 w-3.5" />;
}

// Dot color by importance/type
function timelineDotClass(type: string): string {
  const t = type.toLowerCase();
  if (t.includes('critical') || t.includes('failed') || t.includes('error')) return 'bg-red-500 text-red-500';
  if (t.includes('decision') || t.includes('high')) return 'bg-orange-400 text-orange-400';
  if (t.includes('task') || t.includes('meeting')) return 'bg-blue-500 text-blue-500';
  if (t.includes('agent') || t.includes('team')) return 'bg-green-500 text-green-500';
  return 'bg-gray-400 text-gray-400';
}

function timelineNodeLabel(event: TimelineEvent): string {
  const type = event.type.toLowerCase();
  const d = event.data;
  if (type.includes('agent.created') || type.includes('agent_created')) {
    return `Agent Created: ${String(d.name ?? d.agent_name ?? event.source)}`;
  }
  if (type.includes('task.status_changed') || type.includes('task_status_changed')) {
    const title = String(d.title ?? d.task_title ?? '-');
    const status = String(d.new_status ?? d.status ?? '');
    return status ? `Task ${status}: ${title}` : `Task Changed: ${title}`;
  }
  if (type.includes('task.assigned') || type.includes('task_assigned')) {
    return `Task Assigned: ${String(d.title ?? d.task_title ?? '-')}`;
  }
  if (type.includes('meeting.concluded') || type.includes('meeting_concluded')) {
    return `Meeting Concluded: ${String(d.topic ?? d.meeting_topic ?? '-')}`;
  }
  if (type.includes('meeting')) {
    return `Meeting: ${String(d.topic ?? d.meeting_topic ?? '-')}`;
  }
  if (type.includes('decision.logged') || type.includes('decision_logged')) {
    return `Decision: ${String(d.title ?? d.summary ?? d.content ?? event.source)}`;
  }
  if (type.includes('team.created') || type.includes('team_created')) {
    return `Team Created: ${String(d.name ?? d.team_name ?? event.source)}`;
  }
  return `${event.type}: ${event.source}`;
}

function timelineNodeDetail(event: TimelineEvent): string | null {
  const type = event.type.toLowerCase();
  const d = event.data;
  if (type.includes('agent')) return d.role ? `Role: ${String(d.role)}` : null;
  if (type.includes('task')) {
    const parts: string[] = [];
    if (d.assigned_to) parts.push(`Assigned to: ${String(d.assigned_to)}`);
    if (d.priority) parts.push(`Priority: ${String(d.priority)}`);
    return parts.length ? parts.join(' · ') : null;
  }
  if (type.includes('meeting')) {
    const parts = d.participants;
    return parts && Array.isArray(parts) ? `Participants: ${(parts as string[]).join(', ')}` : null;
  }
  if (type.includes('decision')) {
    return d.rationale ? String(d.rationale) : d.content ? String(d.content) : null;
  }
  return null;
}

function TimelineNode({ event, isLast }: { event: TimelineEvent; isLast: boolean }) {
  const [expanded, setExpanded] = useState(false);
  const detail = timelineNodeDetail(event);
  const dotClass = timelineDotClass(event.type);
  const timeStr = formatTime(event.timestamp, {
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  });

  return (
    <div className="flex gap-3">
      {/* Left timeline rail */}
      <div className="flex flex-col items-center flex-shrink-0">
        <div className={`h-6 w-6 rounded-full flex items-center justify-center flex-shrink-0 mt-0.5 ${dotClass} bg-opacity-15 border border-current`}>
          <TimelineIcon type={event.type} />
        </div>
        {!isLast && <div className="w-px flex-1 bg-border mt-1 mb-1" />}
      </div>
      {/* Content */}
      <div className="pb-3 min-w-0 flex-1">
        <button
          className="w-full text-left flex items-start gap-2 group"
          onClick={() => (detail || Object.keys(event.data).length > 0) && setExpanded(!expanded)}
          type="button"
        >
          <div className="flex-1 min-w-0">
            <div className="flex items-center gap-2">
              <span className="text-xs text-muted-foreground tabular-nums flex-shrink-0">{timeStr}</span>
              <span className="text-xs text-muted-foreground/60 truncate">{event.source}</span>
            </div>
            <span className="text-sm font-medium block truncate mt-0.5">{timelineNodeLabel(event)}</span>
          </div>
          {(detail || Object.keys(event.data).length > 0) && (
            expanded
              ? <ChevronDown className="h-3 w-3 text-muted-foreground flex-shrink-0 mt-1" />
              : <ChevronRight className="h-3 w-3 text-muted-foreground flex-shrink-0 mt-1 opacity-0 group-hover:opacity-100" />
          )}
        </button>
        {expanded && (
          <div className="mt-1 rounded bg-muted/40 px-2 py-1.5 text-xs text-muted-foreground">
            {detail && <p className="mb-1">{detail}</p>}
            <pre className="whitespace-pre-wrap font-mono text-[10px] overflow-auto max-h-32">
              {JSON.stringify(event.data, null, 2)}
            </pre>
          </div>
        )}
      </div>
    </div>
  );
}

// Event types to aggregate for the decision timeline
const TIMELINE_EVENT_TYPES = ['meeting.concluded', 'task.status_changed', 'decision.logged'];

export function DecisionTimeline({ teamId, teamName }: { teamId: string; teamName: string }) {
  const t = useT();
  // Legacy decisions (agent_created, task_assigned, etc.)
  const { data: decisionsData, isLoading: decisionsLoading } = useDecisions(teamId);
  // Rich events from /api/events filtered by relevant types
  const { data: meetingEventsData } = useEvents({ type: 'meeting', limit: 50 });
  const { data: taskEventsData } = useEvents({ type: 'task', limit: 50 });
  const { data: decisionEventsData } = useEvents({ type: 'decision', limit: 50 });

  const allEvents = useMemo<TimelineEvent[]>(() => {
    const seen = new Set<string>();
    const result: TimelineEvent[] = [];

    // Merge legacy decision events
    for (const ev of (decisionsData?.data ?? [])) {
      if (!seen.has(ev.id)) {
        seen.add(ev.id);
        result.push(ev);
      }
    }

    // Merge rich events filtered to relevant types and scoped to team
    const richSources: (typeof meetingEventsData)[] = [meetingEventsData, taskEventsData, decisionEventsData];
    for (const src of richSources) {
      for (const ev of (src?.data ?? [])) {
        // Only include events relevant to this team
        const evTeamId = String(ev.data?.team_id ?? ev.data?.teamId ?? '');
        if (evTeamId && evTeamId !== teamId) continue;
        const evTeamName = String(ev.data?.team_name ?? ev.data?.teamName ?? '');
        if (evTeamName && teamName && !evTeamName.includes(teamName) && !teamName.includes(evTeamName)) continue;

        // Filter to specific event types
        const matchesType = TIMELINE_EVENT_TYPES.some((t) => ev.type === t);
        if (!matchesType) continue;

        if (!seen.has(ev.id)) {
          seen.add(ev.id);
          result.push(ev);
        }
      }
    }

    // Sort descending by timestamp (newest first)
    return result.sort((a, b) => serverTimeMs(b.timestamp) - serverTimeMs(a.timestamp));
  }, [decisionsData, meetingEventsData, taskEventsData, decisionEventsData, teamId, teamName]);

  const isLoading = decisionsLoading;

  return (
    <div className="mt-4 border-t pt-4">
      <h4 className="text-sm font-medium mb-3 flex items-center gap-2">
        <GitBranch className="h-4 w-4" /> {t.projectDetail.decisionTimeline}
      </h4>
      {isLoading ? (
        <Skeleton className="h-16 w-full" />
      ) : allEvents.length === 0 ? (
        <p className="text-xs text-muted-foreground py-3 text-center">{t.projectDetail.noDecisions}</p>
      ) : (
        <div className="max-h-72 overflow-y-auto pr-1">
          {allEvents.map((event, i) => (
            <TimelineNode key={event.id} event={event} isLast={i === allEvents.length - 1} />
          ))}
        </div>
      )}
    </div>
  );
}
