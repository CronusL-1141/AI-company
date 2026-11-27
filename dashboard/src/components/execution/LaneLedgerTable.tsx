import { useMemo, useState } from 'react';
import type { Lane } from '@/api/execution';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { useT } from '@/i18n';
import { formatDateTime, serverTimeMs } from '@/lib/datetime';
import { LaneStateBadge } from './LaneStateBadge';
import { formatActive, laneOutput } from './laneFormat';

// One row per lane, the counterpart of the workflow page's per-agent table. Sorted by
// dispatch time by default; there is no sort by a token total (no total is shown).
type SortKey = 'started' | 'active' | 'tools' | 'output';

const SORTS: Record<SortKey, (lane: Lane) => number> = {
  started: (lane) => serverTimeMs(lane.started_at),
  active: (lane) => lane.active_ms,
  tools: (lane) => lane.tool_calls,
  output: (lane) => lane.output_tokens ?? -1,
};

const TIME = { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' } as const;

export function LaneLedgerTable({ lanes, onSelect }: { lanes: Lane[]; onSelect: (agentId: string) => void }) {
  const t = useT();
  const [sort, setSort] = useState<SortKey>('started');
  // The output column is only as complete as its measurements: say how many are measured.
  const coverage = { measured: lanes.filter((lane) => lane.tokens_measured).length, total: lanes.length };
  const rows = useMemo(() => {
    const value = SORTS[sort];
    const ordered = [...lanes].sort((a, b) => value(a) - value(b));
    return sort === 'started' ? ordered : ordered.reverse();
  }, [lanes, sort]);
  const header = (key: SortKey, label: string) => (
    <TableHead className="text-right">
      <button type="button" className={sort === key ? 'font-semibold text-foreground' : ''} onClick={() => setSort(key)}>
        {label}{sort === key ? (key === 'started' ? ' ↑' : ' ↓') : ''}
      </button>
    </TableHead>
  );
  return (
    <div className="overflow-x-auto rounded-md border">
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>{t.execution.colLane}</TableHead>
            <TableHead>{t.execution.colType}</TableHead>
            <TableHead>{t.execution.colModel}</TableHead>
            <TableHead>{t.execution.colState}</TableHead>
            {header('started', t.execution.colDispatched)}
            <TableHead className="text-right">{t.execution.colLastActive}</TableHead>
            {header('active', t.execution.colActive)}
            {header('output', t.execution.colOutput)}
            {header('tools', t.execution.colTools)}
            <TableHead className="text-right">{t.execution.colFailed}</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {rows.map((lane) => (
            <TableRow key={lane.agent_id} className="cursor-pointer text-xs" onClick={() => onSelect(lane.agent_id)}>
              <TableCell className="max-w-[16rem] truncate font-medium" title={lane.title}>{lane.title}</TableCell>
              <TableCell>{lane.kind === 'leader' ? t.execution.leaderTag : lane.agent_type || lane.agent_name}</TableCell>
              <TableCell>{lane.model || '--'}</TableCell>
              <TableCell><LaneStateBadge state={lane.state} idleMs={lane.idle_ms} /></TableCell>
              <TableCell className="text-right tabular-nums">{formatDateTime(lane.started_at, TIME)}</TableCell>
              <TableCell className="text-right tabular-nums">{formatDateTime(lane.last_active_at, TIME)}</TableCell>
              <TableCell className="text-right tabular-nums">{formatActive(lane.active_ms)}</TableCell>
              <TableCell className="text-right tabular-nums">{laneOutput(t, lane)}</TableCell>
              <TableCell className="text-right tabular-nums">{lane.tool_calls}</TableCell>
              <TableCell className="text-right tabular-nums">{lane.failed_calls}</TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      <p className="border-t px-3 py-1.5 text-xs text-muted-foreground">
        {t.execution.outputCoverage(coverage.measured, coverage.total)}
      </p>
    </div>
  );
}
