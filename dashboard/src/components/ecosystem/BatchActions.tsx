import { useApproveBatch, useCancelBatch, type ShallowBatch } from '@/api/ecosystem';
import { useT } from '@/i18n';

const BATCH_TONE: Record<string, string> = { pending_approval: 'warn', running: 'mute', approved: 'mute', completed: 'ok', cancelled: 'mute' };

/** A batch's status in words, coloured: waiting for approval stands out. */
export function BatchStatusTag({ status }: { status: string }) {
  const t = useT().ecosystem;
  return <span className={`d-tag ${BATCH_TONE[status] ?? 'mute'}`}>{t.batchStatus[status] ?? status}</span>;
}

/**
 * Approve and cancel for a shallow scan batch, where its status allows them. Done, each says so
 * through `onDone`; refused, the reason stays beside the buttons until the next press.
 */
export function BatchActions({ batch, onDone }: { batch: ShallowBatch; onDone: (message: string) => void }) {
  const t = useT().ecosystem;
  const approve = useApproveBatch();
  const cancel = useCancelBatch();
  const canApprove = batch.status === 'pending_approval';
  const canCancel = canApprove || batch.status === 'running';
  if (!canApprove && !canCancel) return null;
  let failure: string | null = null;
  if (approve.error) failure = t.approveFailed(approve.error.message);
  else if (cancel.error) failure = t.cancelFailed(cancel.error.message);
  const busy = approve.isPending || cancel.isPending;
  return (
    <span className="d-acts-row">
      {canApprove && (
        <button type="button" className="d-btn solid" disabled={busy} onClick={() => {
          cancel.reset();
          approve.mutate({ batchId: batch.id, approvedBy: 'user' }, {
            onSuccess: (res) => onDone(t.approved(res.dr_created, res.skipped_count ?? 0)),
          });
        }}>{t.approve}</button>
      )}
      {canCancel && (
        <button type="button" className="d-btn" disabled={busy} onClick={() => {
          approve.reset();
          cancel.mutate(batch.id, { onSuccess: () => onDone(t.cancelled) });
        }}>{t.cancel}</button>
      )}
      {failure && <span role="alert" className="d-trouble inline">{failure}</span>}
    </span>
  );
}
