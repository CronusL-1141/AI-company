import { useState } from 'react';
import { Link } from 'react-router-dom';
import { ChevronLeft } from 'lucide-react';
import { Skeleton } from '@/components/ui/skeleton';
import { Tally } from '@/components/desk/Tally';
import { BatchActions, BatchStatusTag } from '@/components/ecosystem/BatchActions';
import { Pager } from '@/components/ecosystem/Pager';
import { useToast } from '@/components/shared/useToast';
import { useShallowBatches, useCreateShallowBatch, type ShallowBatch } from '@/api/ecosystem';
import { useT, type Translations } from '@/i18n';
import { formatDateTime } from '@/lib/datetime';

const PAGE_SIZE = 50;

function BatchRow({ batch, onDone, t }: { batch: ShallowBatch; onDone: (message: string) => void; t: Translations['ecosystem'] }) {
  return (
    <li className="d-row d-batch">
      <Link to={`/ecosystem/batches/${batch.id}`} className="d-what" title={batch.id}>
        <strong className="cut">{t.batchOf(formatDateTime(batch.created_at, { hour12: false }))}</strong>
        <span className="d-meta">
          <span>{t.triggeredBy[batch.triggered_by] ?? batch.triggered_by}</span>
          <span className="num">{t.candidates(batch.candidates_count)}</span>
          {batch.trigger_reason && <span className="cut" title={batch.trigger_reason}>{batch.trigger_reason}</span>}
        </span>
      </Link>
      <BatchStatusTag status={batch.status} />
      <BatchActions batch={batch} onDone={onDone} />
    </li>
  );
}

/**
 * /ecosystem/batches: the shallow scan batches, the ones waiting for approval counted first, then a
 * page of them at a time. The figures count every batch, as the title does, not the page.
 */
export function EcosystemBatchesPage() {
  const all = useT();
  const t = all.ecosystem;
  const [page, setPage] = useState(1);
  const { data, isLoading, isFetching, error, refetch } = useShallowBatches(PAGE_SIZE, (page - 1) * PAGE_SIZE);
  const create = useCreateShallowBatch();
  const { showToast, toastNode } = useToast();
  const batches = data?.batches ?? [];
  // A service from before the counts answers none: a dash, never a count of the page.
  const count = (status: string) => (data?.status_counts ? data.status_counts[status] ?? 0 : null);
  return (
    <div className="d-page">
      {toastNode}
      <Link to="/ecosystem" className="d-crumb"><ChevronLeft aria-hidden="true" />{t.back}</Link>
      <section className="d-panel">
        <div className="d-bar">
          <h2 className="d-head">{t.batchesTitle}{data && <i className="num">{data.total}</i>}</h2>
          <span className="end" />
          <button type="button" className="d-btn" disabled={isFetching} onClick={() => void refetch()}>{t.refresh}</button>
          <button type="button" className="d-btn solid" disabled={create.isPending} onClick={() => create.mutate(
            { triggered_by: 'user', trigger_reason: t.createReason },
            { onSuccess: (res) => showToast(t.created(res.candidates_count), 6000) },
          )}>{create.isPending ? t.creating : t.create}</button>
        </div>
        {create.error && <p role="alert" className="d-trouble inline">{t.createFailed(create.error.message)}</p>}
        {data && data.total > 0 && (
          <Tally label={t.batchFigures} items={[
            { key: 'pending', label: t.batchStatus.pending_approval, value: count('pending_approval'), tone: count('pending_approval') ? 'warn' : undefined },
            { key: 'running', label: t.batchStatus.running, value: count('running') },
            { key: 'completed', label: t.batchStatus.completed, value: count('completed') },
          ]} />
        )}
        {isLoading && <div className="d-rows">{[0, 1, 2].map((n) => <Skeleton key={n} className="h-12 w-full" />)}</div>}
        {error && <p role="alert" className="d-trouble inline">{all.common.loadFailed(error.message)}</p>}
        {data && batches.length === 0 && <p className="d-none">{t.noBatches}</p>}
        {batches.length > 0 && <ul className="d-rows">{batches.map((b) => <BatchRow key={b.id} batch={b} onDone={(m) => showToast(m, 8000)} t={t} />)}</ul>}
        <Pager page={page} size={PAGE_SIZE} total={data?.total ?? 0} onPage={setPage} />
      </section>
    </div>
  );
}
