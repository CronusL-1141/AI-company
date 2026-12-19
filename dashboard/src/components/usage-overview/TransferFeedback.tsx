import { ApiConnectionError, ApiHttpError } from '@/api/client';
import type { Translations } from '@/i18n';

export interface TransferNotice {
  text: string;
  failed?: boolean;
}

export function TransferFeedback({ notice }: { notice: TransferNotice | null }) {
  if (!notice) return null;
  const style = notice.failed ? 'border-destructive-line bg-destructive-soft text-destructive-ink'
    : 'border-border bg-muted/30 text-foreground';
  return <p role={notice.failed ? 'alert' : 'status'} className={`rounded-md border px-3 py-2 text-sm break-words ${style}`}>{notice.text}</p>;
}

export function transferReason(error: unknown, t: Translations): string {
  const labels = t.usageOverview.transfer.errors;
  if (error instanceof ApiConnectionError) return labels.connection;
  if (error instanceof ApiHttpError && error.detail && typeof error.detail === 'object' && 'code' in error.detail) {
    const code = error.detail.code;
    if (typeof code === 'string' && Object.hasOwn(labels, code)) return labels[code as keyof typeof labels];
  }
  return labels.unknown;
}
