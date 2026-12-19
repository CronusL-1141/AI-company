import { useRef } from 'react';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { useT } from '@/i18n';

/**
 * Asks before a write that cannot be taken back. Says what is lost and how far it reaches; the
 * focus starts on cancel, so Enter does not confirm by accident. A refused write keeps the
 * dialog open with the reason.
 */
export function ConfirmDialog({ open, title, lost, scope, confirmLabel, busyLabel, busy, error, onConfirm, onCancel }: {
  open: boolean;
  title: string;
  /** What the write throws away. */
  lost: string;
  /** How far it reaches. */
  scope: string;
  confirmLabel: string;
  busyLabel: string;
  busy: boolean;
  error: string | null;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  const t = useT();
  const cancel = useRef<HTMLButtonElement>(null);
  return (
    <Dialog open={open} onOpenChange={(next) => { if (!next && !busy) onCancel(); }}>
      <DialogContent initialFocus={cancel} showCloseButton={false}>
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>{lost}</DialogDescription>
        </DialogHeader>
        <p className="text-sm text-muted-foreground">{scope}</p>
        {error && <p role="alert" className="text-sm text-destructive-ink">{error}</p>}
        <DialogFooter>
          <Button ref={cancel} variant="outline" disabled={busy} onClick={onCancel}>{t.common.cancel}</Button>
          <Button variant="destructive" disabled={busy} aria-busy={busy} onClick={onConfirm}>{busy ? busyLabel : confirmLabel}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
