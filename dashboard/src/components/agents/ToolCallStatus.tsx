import { CheckCircle2, Loader2, XCircle } from 'lucide-react';
import type { AgentActivity } from '@/types';
import { useT } from '@/i18n';

export function formatDuration(ms: number | null): string {
  if (ms === null) return '-';
  if (ms < 1000) return `${ms}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

/** How a tool call ended, as an icon named for readers: running, failed or done. */
export function StatusIcon({ status }: { status: AgentActivity['status'] }) {
  const t = useT();
  if (status === 'running') {
    return <Loader2 className="h-3 w-3 animate-spin text-info-ink" aria-label={t.activityLog.ariaRunning} />;
  }
  if (status === 'error') {
    return <XCircle className="h-3 w-3 text-destructive-ink" role="img" aria-label={t.activityLog.ariaError} />;
  }
  return <CheckCircle2 className="h-3 w-3 text-success-ink" role="img" aria-label={t.activityLog.ariaCompleted} />;
}
