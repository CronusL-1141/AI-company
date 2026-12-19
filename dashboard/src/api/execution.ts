import { useInfiniteQuery, useQuery } from '@tanstack/react-query';
import { apiFetch } from './client';
import type { WorkflowRun } from './workflows';
import type { CtxTier, Team } from '@/types';
import { serverTimeMs } from '@/lib/datetime';

// ─────────────────────────────────────────────────────────────────────────────
// Execution lanes (docs/subagent-execution-lanes-design.md §6.6). Shapes mirror
// aiteam.types (ExecutionLanes, LaneDetail, SessionRunsPage); read-only.
// ─────────────────────────────────────────────────────────────────────────────

export type LaneState = 'running' | 'idle' | 'handed_back' | 'ended_unreported' | 'ended';
export type LaneKind = 'leader' | 'subagent';
export type LaneTitleSource = 'dispatch' | 'dispatch_time_paired' | 'agent_name';
export type LaneMarkerKind = 'dispatch' | 'wake' | 'handback' | 'compact';

export interface LaneWindow {
  start: string;
  end: string;
  bucket_seconds: number;
  bucket_count: number;
  span_all: boolean;
}

export interface LaneMarker {
  at: string;
  kind: LaneMarkerKind;
}

export interface Lane {
  agent_id: string;
  session_id: string;
  parent_agent_id: string | null;
  kind: LaneKind;
  title: string;
  title_source: LaneTitleSource;
  agent_name: string;
  agent_type: string;
  harness: string | null;
  model: string;
  state: LaneState;
  /** How long a quiet lane has had no tool call. */
  idle_ms: number | null;
  last_tool: string | null;
  last_tool_running: boolean;
  started_at: string;
  last_active_at: string | null;
  /** Sparse [bucket index, calls, failed calls] within the window. */
  buckets: [number, number, number][];
  markers: LaneMarker[];
  /** Lifetime figures of the lane. */
  active_ms: number;
  tool_calls: number;
  failed_calls: number;
  /** Output layer only; null with tokens_measured false means not measured, never zero. */
  output_tokens: number | null;
  tokens_metric: string;
  tokens_measured: boolean;
  usage_unmeasurable: string | null;
  task_ids: string[];
  resume_count: number;
}

export interface LaneSession {
  session_id: string;
  project_id: string | null;
  team_id: string | null;
  leader_agent_id: string | null;
  leader_name: string;
  /** As the session's host shows it; null when it has none, absent from an older service. */
  title?: string | null;
  harness: string | null;
  state: LaneState | null;
  idle_ms: number | null;
  lane_count: number;
}

export interface LaneWorkflowRun {
  wf_id: string;
  name: string;
  status: string;
  started_at: string | null;
  completed_at: string | null;
  agent_count: number;
  tokens_metric: string;
}

export interface ExecutionLanes {
  window: LaneWindow;
  sessions: LaneSession[];
  lanes: Lane[];
  workflow_runs: LaneWorkflowRun[];
  /** lanes_measured: lanes in the window whose output is measured (the coverage of the output shown). */
  totals: { lanes_total: number; lanes_in_window: number; lanes_measured: number; peak_concurrency: number };
  complete: boolean;
  next_cursor: string | null;
}

export interface LaneNote {
  at: string;
  kind: 'dispatch' | 'wake' | 'handback';
  title: string;
  body_head: string;
  model: string;
  caller_agent_id: string | null;
  caller_name: string;
  paired_by_time: boolean;
}

export interface LaneUsage {
  tokens_metric: string;
  output_tokens: number | null;
  input_tokens: number | null;
  cache_creation_tokens: number | null;
  cache_read_tokens: number | null;
  reasoning_output_tokens: number | null;
  measured_at: string | null;
  source: string | null;
  unmeasurable: string | null;
  ctx_pct: number | null;
  ctx_tokens: number | null;
  ctx_window: number | null;
  ctx_measured_at: string | null;
  ctx_tier: CtxTier | null;
}

export interface LaneDetail {
  lane: Lane;
  window: LaneWindow;
  dispatch: LaneNote | null;
  handback: LaneNote | null;
  segments: { start: string; end: string | null; opened_by: LaneMarkerKind }[];
  usage: LaneUsage;
  memo_calls: number;
  report_calls: number;
  complete: boolean;
}

/** Leader and subagent output are separate populations, never added; the subagent sum
 *  comes with its coverage (dispatches_attributed of dispatches_total, the rest by reason). */
export interface SessionRunSummary {
  session_id: string | null;
  /** As the session's host shows it; null when it has none, absent from an older service. */
  title?: string | null;
  dispatches_total: number;
  dispatches_attributed: number;
  unattributed_reasons: Record<string, number>;
  subagent_output_tokens: number | null;
  leader_output_tokens: number | null;
  active_ms: number;
  started_at: string | null;
  last_active_at: string | null;
  /** Sparse [bucket index, calls] over first-to-last activity. */
  strip: [number, number][];
  strip_buckets: number;
}

export interface SessionRun {
  kind: 'session' | 'workflow' | 'team';
  team: Team;
  run: WorkflowRun | null;
  session: SessionRunSummary | null;
  has_subagents: boolean;
}

export interface SessionRunsPage {
  items: SessionRun[];
  total: number;
  next_cursor: string | null;
  complete: boolean;
}

/** A window the caller picked; none means the session's last six hours of activity. */
export type LaneWindowRequest = { start: string; end: string } | { span: 'all' } | null;

/** Polling interval while a window reaches the present and a lane is live (the workflow page uses the same). */
export const LANE_REFRESH_MS = 15_000;

/** Which of a session's lanes are asked for: all, or the subagents that no longer work (its done count). */
export type LaneMembers = 'all' | 'finished';

export function lanesPath(sessionId: string, window: LaneWindowRequest, cursor?: string, limit = 100,
  members: LaneMembers = 'all'): string {
  const params = new URLSearchParams({ session_id: sessionId, limit: String(limit) });
  if (window && 'span' in window) params.set('span', 'all');
  if (window && 'start' in window) {
    params.set('start', window.start);
    params.set('end', window.end);
  }
  if (members === 'finished') params.set('finished_only', 'true');
  if (cursor) params.set('cursor', cursor);
  return `/api/execution/lanes?${params.toString()}`;
}

/** Whether a page of lanes should keep polling: its window reaches now and something is live. */
export function lanesAreLive(page: ExecutionLanes | undefined, nowMs: number): boolean {
  if (!page) return false;
  const end = serverTimeMs(page.window.end);
  return end >= nowMs && page.lanes.some((lane) => lane.state === 'running' || lane.state === 'idle');
}

export function useSessionLanes(sessionId: string, window: LaneWindowRequest, members: LaneMembers = 'all') {
  return useInfiniteQuery({
    queryKey: ['execution', 'lanes', sessionId, window, members],
    queryFn: ({ pageParam }) => apiFetch<ExecutionLanes>(lanesPath(sessionId, window, pageParam, undefined, members)),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
    enabled: !!sessionId,
    refetchInterval: (query) => (lanesAreLive(query.state.data?.pages[0], Date.now()) ? LANE_REFRESH_MS : false),
  });
}

export function useLaneDetail(agentId: string | null) {
  return useQuery({
    queryKey: ['execution', 'lane', agentId],
    queryFn: () => apiFetch<LaneDetail>(`/api/execution/lanes/${agentId}`),
    enabled: !!agentId,
  });
}

export function sessionRunsPath(projectId: string, cursor: string | undefined, onlyWithSubagents: boolean): string {
  const params = new URLSearchParams({ limit: '20' });
  if (cursor) params.set('cursor', cursor);
  if (onlyWithSubagents) params.set('only_with_subagents', 'true');
  return `/api/projects/${projectId}/session-runs?${params.toString()}`;
}

export function useProjectSessionRuns(projectId: string, cursor: string | undefined, onlyWithSubagents: boolean) {
  return useQuery({
    queryKey: ['projects', projectId, 'session-runs', cursor ?? '', onlyWithSubagents],
    queryFn: () => apiFetch<SessionRunsPage>(sessionRunsPath(projectId, cursor, onlyWithSubagents)),
    enabled: !!projectId,
    refetchInterval: 60_000,
  });
}
