import type { Lane, LaneState, SessionRunSummary } from '@/api/execution';
import type { Translations } from '@/i18n';
import { formatDurationMs } from '@/lib/datetime';
import { formatTokenCount } from '@/lib/usageCount';

/** A state's text: always shown next to its icon, never colour alone (§6.8). */
export function laneStateLabel(t: Translations, state: LaneState, idleMs: number | null): string {
  switch (state) {
    case 'running':
      return t.execution.stateRunning;
    case 'idle':
      return t.execution.stateIdle(Math.max(1, Math.floor((idleMs ?? 0) / 60_000)));
    case 'handed_back':
      return t.execution.stateHandedBack;
    case 'ended_unreported':
      return t.execution.stateEndedUnreported;
    default:
      return t.execution.stateEnded;
  }
}

/** A usage metric in words (`usage_sum`, `ctx_last`); a metric newer than this page as written. */
export function metricName(t: Translations, metric: string): string {
  return t.execution.metricNames[metric as keyof Translations['execution']['metricNames']] ?? metric;
}

export function isLive(state: LaneState): boolean {
  return state === 'running' || state === 'idle';
}

/** Milliseconds as "2h 22m" / "45m 0s" / "40s". */
export function formatActive(ms: number): string {
  return formatDurationMs(ms);
}

/** The output layer as shown on a lane: "≈" while live, "Not measured" when there is no measurement. */
export function laneOutput(t: Translations, lane: Pick<Lane, 'output_tokens' | 'tokens_measured' | 'state'>): string {
  if (!lane.tokens_measured || lane.output_tokens == null) return t.execution.notMeasured;
  return `${isLive(lane.state) ? '≈' : ''}${formatTokenCount(lane.output_tokens)}`;
}

/** "5 subagents · active 3h 12m · subagent output 204K (4/5 measured)"; without subagents, the Leader's.
 *  The subagent sum names its coverage whenever some dispatches are unattributed. */
export function sessionSummaryText(t: Translations, summary: SessionRunSummary): string {
  const output = (value: number | null) => (value === null ? t.execution.notMeasured : formatTokenCount(value));
  const active = t.execution.historyActive(formatActive(summary.active_ms));
  if (summary.dispatches_total === 0) {
    return [t.execution.historyNoSubagents, active, t.execution.historyLeaderOutput(output(summary.leader_output_tokens))].join(' · ');
  }
  const coverage = summary.dispatches_attributed < summary.dispatches_total
    ? t.execution.historyCoverage(summary.dispatches_attributed, summary.dispatches_total) : '';
  return [t.execution.historySubagents(summary.dispatches_total), active,
    t.execution.historySubagentOutput(output(summary.subagent_output_tokens)) + coverage].join(' · ');
}
