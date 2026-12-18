import type { CSSProperties } from 'react';
import { Link } from 'react-router-dom';
import { Check, Mail, Play, RefreshCw, X } from 'lucide-react';
import type { Lane, LaneMarkerKind, LaneWindow, LaneWorkflowRun } from '@/api/execution';
import { Badge } from '@/components/ui/badge';
import { StatusBadge as WorkflowStatusBadge } from '@/pages/WorkflowsPage';
import { useT } from '@/i18n';
import type { Translations } from '@/i18n';
import { epochMsToIso, formatDateTime, serverTimeMs } from '@/lib/datetime';
import {
  axisTicks,
  bucketBox,
  intensityLevel,
  laneTree,
  nowPercent,
  quietSpan,
  timePercent,
} from '@/lib/laneGeometry';
import { cn } from '@/lib/utils';
import { LANE_STATE_STYLE, LaneStateBadge } from './LaneStateBadge';
import { formatActive, laneOutput } from './laneFormat';

const GRID = 'grid grid-cols-[minmax(11rem,17rem)_minmax(12rem,1fr)_22rem] items-center gap-x-3';
const FIGURES = 'grid grid-cols-[8.5rem_3.75rem_5.5rem_3rem] items-center gap-x-1';
const LEVEL_OPACITY = ['opacity-0', 'opacity-35', 'opacity-65', 'opacity-100'] as const;
const QUIET_STRIPES: CSSProperties = {
  backgroundImage: 'repeating-linear-gradient(135deg, color-mix(in oklab, var(--warning) 45%, transparent) 0 4px, transparent 4px 8px)',
};

const MARKER_ICON: Record<LaneMarkerKind, typeof Play> = {
  dispatch: Play,
  wake: Mail,
  handback: Check,
  compact: RefreshCw,
};

function markerLabel(t: Translations, kind: LaneMarkerKind): string {
  return {
    dispatch: t.execution.legendDispatch,
    wake: t.execution.legendWake,
    handback: t.execution.legendHandback,
    compact: t.execution.legendCompact,
  }[kind];
}

function tickLabel(atMs: number, window: LaneWindow): string {
  const spanMs = serverTimeMs(window.end) - serverTimeMs(window.start);
  const iso = epochMsToIso(atMs);
  return spanMs > 24 * 3600 * 1000
    ? formatDateTime(iso, { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
    : formatDateTime(iso, { hour: '2-digit', minute: '2-digit', hour12: false });
}

function TimeAxis({ window }: { window: LaneWindow }) {
  const t = useT();
  return (
    <div className="relative h-5 text-[10px] text-muted-foreground tabular-nums" title={t.execution.colActivity}>
      {axisTicks(window).map(([percent, at]) => (
        <span key={at} className="absolute -translate-x-1/2 whitespace-nowrap" style={{ left: `${percent}%` }}>
          {tickLabel(at, window)}
        </span>
      ))}
    </div>
  );
}

function ActivityStrip({ lane, window, maxCalls, nowMs }: {
  lane: Lane;
  window: LaneWindow;
  maxCalls: number;
  nowMs: number;
}) {
  const t = useT();
  const fill = lane.kind === 'leader' ? 'bg-muted-foreground' : LANE_STATE_STYLE[lane.state].fill;
  const quiet = lane.state === 'idle' ? quietSpan(lane.last_active_at, window, nowMs) : null;
  const now = nowPercent(window, nowMs);
  return (
    <div className="relative h-6 rounded bg-muted/40" data-testid="lane-strip">
      {lane.buckets.map(([index, calls, failed]) => {
        const box = bucketBox(index, window.bucket_count);
        return (
          <div key={index} className="absolute inset-y-1" style={{ left: `${box.left}%`, width: `${box.width}%` }}
            title={`${calls}`}>
            <div className={cn('h-full w-full rounded-[1px]', fill, LEVEL_OPACITY[intensityLevel(calls, maxCalls)])} />
            {failed > 0 && (
              <X className="absolute -top-1 left-1/2 h-2.5 w-2.5 -translate-x-1/2 text-destructive-ink" strokeWidth={3}
                aria-label={t.execution.legendFailed} />
            )}
          </div>
        );
      })}
      {quiet && (
        <div className="absolute inset-y-1 rounded-[1px]" style={{ left: `${quiet.left}%`, width: `${quiet.width}%`, ...QUIET_STRIPES }}
          aria-label={t.execution.legendQuiet} />
      )}
      {lane.markers.map((marker) => {
        const at = timePercent(marker.at, window);
        if (at === null) return null;
        const Icon = MARKER_ICON[marker.kind];
        return (
          <Icon key={`${marker.kind}-${marker.at}`} className="absolute top-1/2 h-3 w-3 -translate-x-1/2 -translate-y-1/2 rounded-full bg-background p-[1px] text-foreground ring-1 ring-border"
            style={{ left: `${at}%` }} aria-label={markerLabel(t, marker.kind)}>
            <title>{`${markerLabel(t, marker.kind)} ${formatDateTime(marker.at)}`}</title>
          </Icon>
        );
      })}
      {now !== null && <div className="absolute inset-y-0 w-px border-l border-dashed border-foreground/50" style={{ left: `${now}%` }} />}
    </div>
  );
}

function LaneTitle({ lane, depth, names }: { lane: Lane; depth: number; names: Map<string, string> }) {
  const t = useT();
  const parent = lane.parent_agent_id ? names.get(lane.parent_agent_id) : undefined;
  const meta = [
    lane.kind === 'leader' ? t.execution.leaderTag : lane.agent_type || lane.agent_name,
    lane.model,
    parent && depth > 0 ? t.execution.dispatchedBy(parent) : '',
    lane.resume_count > 0 ? t.execution.resumed(lane.resume_count) : '',
  ].filter(Boolean);
  return (
    <div className="min-w-0" style={{ paddingLeft: `${depth * 1}rem` }}>
      <div className="flex items-center gap-1.5 min-w-0">
        {depth > 0 && <span className="text-muted-foreground">↳</span>}
        <span className="truncate text-sm font-medium" title={lane.title}>{lane.title}</span>
        {lane.task_ids.slice(0, 2).map((id) => (
          <span key={id} className="shrink-0 font-mono text-[10px] text-muted-foreground" title={id}>#{id.slice(0, 4)}</span>
        ))}
      </div>
      <div className="flex items-center gap-1.5 text-[11px] text-muted-foreground min-w-0">
        <span className="truncate">{meta.join(' · ')}</span>
        {lane.title_source === 'agent_name' && lane.kind !== 'leader' && (
          <span className="shrink-0 italic">{t.execution.titleFromName}</span>
        )}
        {lane.title_source === 'dispatch_time_paired' && (
          <span className="shrink-0 italic">{t.execution.pairedByTime}</span>
        )}
      </div>
    </div>
  );
}

function LaneFigures({ lane }: { lane: Lane }) {
  const t = useT();
  const hover = lane.last_tool
    ? `${t.execution.lastCall(lane.last_tool)}${lane.last_tool_running ? t.execution.stillRunning : ''}`
    : undefined;
  return (
    <div className={cn(FIGURES, 'text-xs tabular-nums')}>
      <span title={hover}><LaneStateBadge state={lane.state} idleMs={lane.idle_ms} /></span>
      <span className="text-right">{formatActive(lane.active_ms)}</span>
      <span className="text-right whitespace-nowrap" title={lane.state === 'running' || lane.state === 'idle' ? t.execution.approxHint : undefined}>
        {laneOutput(t, lane)}
      </span>
      <span className="text-right">{lane.tool_calls}</span>
    </div>
  );
}

function WorkflowRunBar({ run, window }: { run: LaneWorkflowRun; window: LaneWindow }) {
  const t = useT();
  const start = timePercent(run.started_at, window) ?? 0;
  const end = timePercent(run.completed_at, window) ?? (run.completed_at ? 100 : (nowPercent(window, Date.now()) ?? 100));
  return (
    <div className={cn(GRID, 'py-1.5')}>
      <Link to={`/workflows/${run.wf_id}`} className="min-w-0 truncate text-sm text-primary hover:underline" title={run.wf_id}>
        {run.name || run.wf_id}
      </Link>
      <div className="relative h-6 rounded bg-muted/40">
        <div className="absolute inset-y-1 rounded bg-series-7/60" style={{ left: `${start}%`, width: `${Math.max(0.5, end - start)}%` }} />
      </div>
      <div className="flex items-center gap-2 text-xs">
        <WorkflowStatusBadge status={run.status} />
        <span className="text-muted-foreground">{t.execution.workflowRunAgents(run.agent_count)}</span>
        <Badge variant="outline" className="font-mono text-[10px]" title={t.execution.workflowMetric}>{run.tokens_metric}</Badge>
      </div>
    </div>
  );
}

function Legend() {
  const t = useT();
  const items: [typeof Play, string][] = [
    [Play, t.execution.legendDispatch], [Mail, t.execution.legendWake], [Check, t.execution.legendHandback],
    [X, t.execution.legendFailed], [RefreshCw, t.execution.legendCompact],
  ];
  return (
    <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-muted-foreground">
      {items.map(([Icon, label]) => (
        <span key={label} className="inline-flex items-center gap-1"><Icon className="h-3 w-3" aria-hidden="true" />{label}</span>
      ))}
      <span className="inline-flex items-center gap-1">
        <span className="inline-block h-3 w-4 rounded-[1px]" style={QUIET_STRIPES} />{t.execution.legendQuiet}
      </span>
      <span className="inline-flex items-center gap-1">
        <span className="inline-block h-3 border-l border-dashed border-foreground/50" />{t.execution.legendNow}
      </span>
    </div>
  );
}

export function LaneTimeline({ lanes, window, workflowRuns, nowMs, onSelect }: {
  lanes: Lane[];
  window: LaneWindow;
  workflowRuns: LaneWorkflowRun[];
  nowMs: number;
  onSelect: (agentId: string) => void;
}) {
  const t = useT();
  const maxCalls = Math.max(1, ...lanes.flatMap((lane) => lane.buckets.map(([, calls]) => calls)));
  const names = new Map(lanes.map((lane) => [lane.agent_id, lane.title]));
  return (
    <div className="space-y-2">
      <div className="overflow-x-auto">
        <div className="min-w-[52rem]">
          <div className={cn(GRID, 'border-b pb-1 text-[11px] font-medium text-muted-foreground')}>
            <span>{t.execution.colLane}</span>
            <TimeAxis window={window} />
            <div className={FIGURES}>
              <span>{t.execution.colState}</span>
              <span className="text-right">{t.execution.colActive}</span>
              <span className="text-right">{t.execution.colOutput}</span>
              <span className="text-right">{t.execution.colTools}</span>
            </div>
          </div>
          <div className="divide-y">
            {laneTree(lanes).map(({ lane, depth }) => (
              <button key={lane.agent_id} type="button" onClick={() => onSelect(lane.agent_id)}
                className={cn(GRID, 'w-full py-1.5 text-left hover:bg-muted/40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring')}>
                <LaneTitle lane={lane} depth={depth} names={names} />
                <ActivityStrip lane={lane} window={window} maxCalls={maxCalls} nowMs={nowMs} />
                <LaneFigures lane={lane} />
              </button>
            ))}
          </div>
          {workflowRuns.length > 0 && (
            <div className="mt-3 border-t pt-2">
              <p className="mb-1 text-xs font-medium text-muted-foreground">{t.execution.workflowRuns}</p>
              {workflowRuns.map((run) => <WorkflowRunBar key={run.wf_id} run={run} window={window} />)}
            </div>
          )}
        </div>
      </div>
      <Legend />
    </div>
  );
}
