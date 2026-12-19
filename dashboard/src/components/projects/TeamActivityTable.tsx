import { useMemo, useState } from 'react';
import { Filter } from 'lucide-react';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { StatusIcon, formatDuration } from '@/components/agents/ToolCallStatus';
import type { useT } from '@/i18n';
import { formatTime } from '@/lib/datetime';
import type { ActivityRow } from '@/api/activities';

/* ── Activity Table ── */

interface ActivityTableProps {
  /** Undefined: not loaded. */
  activities: ActivityRow[] | undefined;
  loading: boolean;
  t: ReturnType<typeof useT>;
}

const who = (activity: ActivityRow) => activity.agent_name ?? activity.agent_id;
/** A member as people read it: its name, else the first eight characters of its id (the whole on hover). */
const shown = (name: string) => (/^[0-9a-f]{8}-[0-9a-f-]{27,}$/i.test(name) ? name.slice(0, 8) : name);

/** A team's latest tool calls, a row each as the overview's steps: when, who, which tool, on what, how long, how it ended. */
export function ActivityTable({ activities: loaded, loading, t }: ActivityTableProps) {
  const d = t.projectDetail;
  const activities = useMemo(() => loaded ?? [], [loaded]);
  const [agentFilter, setAgentFilter] = useState('__all__');
  const [groupByAgent, setGroupByAgent] = useState(false);

  const agentNames = useMemo(() => [...new Set(activities.map(who).filter(Boolean))].sort(), [activities]);
  const filtered = useMemo(
    () => (agentFilter === '__all__' ? activities : activities.filter((a) => who(a) === agentFilter)),
    [activities, agentFilter],
  );
  // Grouped, each member's rows together; else the newest fifty as they came.
  const groups = useMemo(() => {
    if (!groupByAgent) return new Map([['__all__', filtered.slice(0, 50)]]);
    const map = new Map<string, ActivityRow[]>();
    for (const a of filtered.slice(0, 100)) map.set(who(a), [...(map.get(who(a)) ?? []), a]);
    return map;
  }, [filtered, groupByAgent]);

  if (activities.length === 0) {
    let empty = t.common.notLoaded;
    if (loaded) empty = d.noActivity;
    else if (loading) empty = t.common.loading;
    return <p className="d-none">{empty}</p>;
  }
  return (
    <div className="d-team-log">
      {agentNames.length > 1 && (
        <div className="d-bar">
          <Select value={agentFilter} onValueChange={(v) => setAgentFilter(v ?? '__all__')}>
            <SelectTrigger size="sm" className="w-[150px]" aria-label={d.allAgents}>
              <Filter className="h-3 w-3 text-muted-foreground" aria-hidden="true" />
              <SelectValue placeholder={d.allAgents} />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="__all__">{d.allAgents}</SelectItem>
              {agentNames.map((name) => <SelectItem key={name} value={name}>{shown(name)}</SelectItem>)}
            </SelectContent>
          </Select>
          <button type="button" className="d-btn" aria-pressed={groupByAgent} onClick={() => setGroupByAgent((v) => !v)}>
            {d.groupByAgent}
          </button>
        </div>
      )}
      <ol className="d-log d-acts" aria-label={d.activityTracking}>
        {[...groups.entries()].flatMap(([name, rows]) => [
          ...(groupByAgent ? [<li key={`group-${name}`} className="grp" title={name}>{shown(name)}<span className="num"> {rows.length}</span></li>] : []),
          ...rows.map((a) => (
            <li key={a.id}>
              <time className="num" dateTime={a.timestamp}>{formatTime(a.timestamp, { hour12: false })}</time>
              <span className="cut" title={who(a)}>{shown(who(a))}</span>
              <b className="cut font-mono">{a.tool_name}</b>
              <code className="cut" title={a.input_summary}>{a.input_summary || '-'}</code>
              <span className="num">{formatDuration(a.duration_ms)}</span>
              <StatusIcon status={a.status} />
            </li>
          )),
        ])}
      </ol>
    </div>
  );
}
