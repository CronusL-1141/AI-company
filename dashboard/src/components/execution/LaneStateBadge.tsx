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
  running: { icon: CircleDot, tone: 'text-blue-700 dark:text-blue-300', fill: 'bg-blue-500' },
  idle: { icon: AlertTriangle, tone: 'text-amber-700 dark:text-amber-300', fill: 'bg-blue-500' },
  handed_back: { icon: CheckCircle2, tone: 'text-green-700 dark:text-green-300', fill: 'bg-green-600' },
  ended_unreported: { icon: XCircle, tone: 'text-red-700 dark:text-red-300', fill: 'bg-red-500' },
  ended: { icon: Circle, tone: 'text-muted-foreground', fill: 'bg-slate-500' },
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
