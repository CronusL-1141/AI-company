import { AlertTriangle, CheckCircle2, Circle, CircleDot, XCircle } from 'lucide-react';
import type { LaneState } from '@/api/execution';
import { cn } from '@/lib/utils';
import { useT } from '@/i18n';
import { laneStateLabel } from './laneFormat';

// Icon, colour and text together: green, amber and grey are under 3:1 against white,
// so the colour never carries the state alone (docs/subagent-execution-lanes-design.md §6.8).
// `fill` colours a lane's activity cells: a quiet lane's cells are its work, drawn like a
// running one's; the quiet stretch after them carries the amber stripes.
export const LANE_STATE_STYLE: Record<LaneState, { icon: typeof Circle; tone: string; fill: string }> = {
  running: { icon: CircleDot, tone: 'text-info-ink', fill: 'bg-info' },
  idle: { icon: AlertTriangle, tone: 'text-warning-ink', fill: 'bg-info' },
  handed_back: { icon: CheckCircle2, tone: 'text-success-ink', fill: 'bg-success' },
  ended_unreported: { icon: XCircle, tone: 'text-destructive-ink', fill: 'bg-destructive' },
  ended: { icon: Circle, tone: 'text-muted-foreground', fill: 'bg-muted-foreground' },
};

export function LaneStateBadge({ state, idleMs, className }: {
  state: LaneState;
  idleMs: number | null;
  className?: string;
}) {
  const t = useT();
  const style = LANE_STATE_STYLE[state] ?? LANE_STATE_STYLE.ended;
  const Icon = style.icon;
  return (
    <span className={cn('inline-flex items-center gap-1 text-xs font-medium whitespace-nowrap', style.tone, className)}>
      <Icon className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
      {laneStateLabel(t, state, idleMs)}
    </span>
  );
}
