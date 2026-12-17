import { useMemo, useState } from 'react';
import { Bot, Filter, History } from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { StatusIcon, formatDuration } from '@/components/agents/ActivityLog';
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

export function ActivityTable({ activities: loaded, loading, t }: ActivityTableProps) {
  const activities = useMemo(() => loaded ?? [], [loaded]);
  const [agentFilter, setAgentFilter] = useState('__all__');
  const [groupByAgent, setGroupByAgent] = useState(false);

  // Unique agent names for the filter dropdown
  const agentNames = useMemo(() => {
    const names = new Set<string>();
    for (const a of activities) {
      const name = a.agent_name ?? a.agent_id;
      if (name) names.add(name);
    }
    return Array.from(names).sort();
  }, [activities]);

  const filtered = useMemo(() => {
    if (agentFilter === '__all__') return activities;
    return activities.filter((a) => (a.agent_name ?? a.agent_id) === agentFilter);
  }, [activities, agentFilter]);

  // Group rows by agent name when groupByAgent is true
  const groups = useMemo<Map<string, ActivityRow[]>>(() => {
    if (!groupByAgent) {
      const map = new Map<string, ActivityRow[]>();
      map.set('__all__', filtered.slice(0, 50));
      return map;
    }
    const map = new Map<string, ActivityRow[]>();
    for (const a of filtered.slice(0, 100)) {
      const key = a.agent_name ?? a.agent_id;
      if (!map.has(key)) map.set(key, []);
      map.get(key)!.push(a);
    }
    return map;
  }, [filtered, groupByAgent]);

  return (
    <div className="mt-4 border-t pt-4">
      <div className="flex items-center justify-between mb-2 gap-2 flex-wrap">
        <h4 className="text-sm font-medium flex items-center gap-2">
          <History className="h-4 w-4" /> {t.projectDetail.activityTracking}
        </h4>
        <div className="flex items-center gap-2">
          {/* Agent filter */}
          {agentNames.length > 1 && (
            <Select value={agentFilter} onValueChange={(v) => setAgentFilter(v ?? '__all__')}>
              <SelectTrigger className="h-7 text-xs w-[140px]">
                <Filter className="h-3 w-3 mr-1 text-muted-foreground" />
                <SelectValue placeholder={t.projectDetail.allAgents} />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="__all__">{t.projectDetail.allAgents}</SelectItem>
                {agentNames.map((name) => (
                  <SelectItem key={name} value={name}>{name}</SelectItem>
                ))}
              </SelectContent>
            </Select>
          )}
          {/* Group by agent toggle */}
          {agentNames.length > 1 && (
            <Button
              size="sm"
              variant={groupByAgent ? 'default' : 'outline'}
              className="h-7 text-xs px-2"
              onClick={() => setGroupByAgent((v) => !v)}
              type="button"
            >
              Group
            </Button>
          )}
        </div>
      </div>

      {activities.length === 0 ? (
        <p className="text-xs text-muted-foreground py-3 text-center">
          {loaded ? t.projectDetail.noActivityHint : loading ? t.common.loading : t.common.notLoaded}
        </p>
      ) : (
        <div className="rounded-md border overflow-hidden">
          <div className="max-h-72 overflow-y-auto">
            <Table>
              <TableHeader className="sticky top-0 bg-background z-10">
                <TableRow>
                  <TableHead className="text-xs py-1.5 h-auto">{t.projectDetail.colTime}</TableHead>
                  <TableHead className="text-xs py-1.5 h-auto">{t.projectDetail.colAgent}</TableHead>
                  <TableHead className="text-xs py-1.5 h-auto">{t.projectDetail.colTool}</TableHead>
                  <TableHead className="text-xs py-1.5 h-auto">{t.projectDetail.colSummary}</TableHead>
                  <TableHead className="text-xs py-1.5 h-auto text-right">{t.projectDetail.colDuration}</TableHead>
                  <TableHead className="text-xs py-1.5 h-auto text-center">{t.projectDetail.colStatus}</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {Array.from(groups.entries()).map(([groupKey, rows]) => (
                  <>
                    {/* Group header row when grouping is active */}
                    {groupByAgent && (
                      <TableRow key={`group-${groupKey}`} className="bg-muted/50 hover:bg-muted/50">
                        <TableCell colSpan={6} className="text-xs font-semibold py-1 text-muted-foreground">
                          <Bot className="h-3 w-3 inline mr-1" />
                          {groupKey}
                          <span className="ml-1 font-normal">({rows.length})</span>
                        </TableCell>
                      </TableRow>
                    )}
                    {rows.map((a) => (
                      <ActivityLine key={a.id} activity={a} />
                    ))}
                  </>
                ))}
              </TableBody>
            </Table>
          </div>
        </div>
      )}
    </div>
  );
}

function ActivityLine({ activity: a }: { activity: ActivityRow }) {
  return (
    <TableRow className="text-xs">
      <TableCell className="py-1 text-muted-foreground whitespace-nowrap">
        {formatTime(a.timestamp, { hour12: false })}
      </TableCell>
      <TableCell className="py-1 max-w-[80px]">
        <span className="truncate block" title={a.agent_name ?? a.agent_id}>
          {a.agent_name ?? a.agent_id}
        </span>
      </TableCell>
      <TableCell className="py-1 font-mono">{a.tool_name}</TableCell>
      <TableCell className="py-1 max-w-[200px] text-muted-foreground">
        <span className="truncate block" title={a.input_summary}>{a.input_summary || '-'}</span>
      </TableCell>
      <TableCell className="py-1 text-right whitespace-nowrap">{formatDuration(a.duration_ms)}</TableCell>
      <TableCell className="py-1 text-center"><StatusIcon status={a.status} /></TableCell>
    </TableRow>
  );
}
