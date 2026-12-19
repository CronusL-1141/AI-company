import { Badge } from '@/components/ui/badge';
import type { WorkflowStatus } from '@/api/workflows';
import { useT, type Translations } from '@/i18n';
import { cn } from '@/lib/utils';

const STATUS_STYLES: Record<string, string> = {
  planned: 'border-border text-muted-foreground',
  running: 'border-info-line bg-info-soft text-info-ink',
  completed: 'border-success-line bg-success-soft text-success-ink',
  interrupted: 'border-warning-line bg-warning-soft text-warning-ink',
  killed: 'border-destructive-line bg-destructive-soft text-destructive-ink',
  failed: 'border-destructive-line bg-destructive-soft text-destructive-ink',
};

/** Running and interrupted runs are live: their figures are estimates and their lanes still move. */
export function isLiveStatus(status: WorkflowStatus): boolean {
  return status === 'running' || status === 'interrupted';
}

export function runStatusLabel(t: Translations, status: WorkflowStatus): string {
  const labels: Record<string, string> = {
    planned: t.workflows.statusPlanned,
    running: t.workflows.statusRunning,
    completed: t.workflows.statusCompleted,
    interrupted: t.workflows.statusInterrupted,
    killed: t.workflows.statusKilled,
    failed: t.workflows.statusFailed,
  };
  return labels[status] ?? status;
}

/** A workflow run's status as a badge; a status newer than this page is shown as written. */
export function RunStatusBadge({ status }: { status: WorkflowStatus }) {
  const t = useT();
  return (
    <Badge variant="outline" className={cn('gap-1', STATUS_STYLES[status] ?? STATUS_STYLES.planned)}>
      {status === 'running' && <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-current" />}
      {runStatusLabel(t, status)}
    </Badge>
  );
}

/** Milliseconds as "850ms", "42s", "3m 5s", "2h 7m"; none as a dash. */
export function fmtDuration(ms: number | null | undefined): string {
  if (ms == null) return '—';
  if (ms < 1000) return `${ms}ms`;
  const s = Math.round(ms / 1000);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${s % 60}s`;
  return `${Math.floor(m / 60)}h ${m % 60}m`;
}
