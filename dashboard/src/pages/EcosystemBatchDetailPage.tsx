import { useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { ChevronLeft, ExternalLink } from 'lucide-react';
import { StarCount } from '@/components/ecosystem/RepoCard';
import { Skeleton } from '@/components/ui/skeleton';
import { FoldToggle } from '@/components/desk/Fold';
import { BatchActions, BatchStatusTag } from '@/components/ecosystem/BatchActions';
import { useToast } from '@/components/shared/useToast';
import { useShallowBatch, useShallowBatchItems, type ShallowBatch, type ShallowBatchItem } from '@/api/ecosystem';
import { ApiHttpError } from '@/api/client';
import { useT, type Translations } from '@/i18n';
import { formatDateTime } from '@/lib/datetime';
import { cn } from '@/lib/utils';

type Texts = Translations['ecosystem'];

/** Candidates shown before the rest is folded. */
const ITEMS_SHOWN = 20;

const when = (iso: string | null) => (iso ? formatDateTime(iso, { hour12: false }) : '-');

function BatchFacts({ batch, t }: { batch: ShallowBatch; t: Texts }) {
  const facts: Array<[string, string | number, string?]> = [
    [t.trigger, t.triggeredBy[batch.triggered_by] ?? batch.triggered_by],
    [t.candidateCount, batch.candidates_count],
    [t.createdAt, when(batch.created_at)],
    [t.approvedAt, when(batch.approved_at)],
    [t.completedAt, when(batch.completed_at)],
  ];
  if (batch.status !== 'pending_approval') {
    facts.push([t.newRepos, batch.new_repos_count, 'ok'], [t.updatedRepos, batch.updated_repos_count],
      [t.metadataChanged, batch.metadata_changed_count, 'warn'], [t.failedRepos, batch.failed_count, batch.failed_count ? 'bad' : undefined]);
  }
  return (
    <dl className="d-facts">
      {facts.map(([label, value, tone]) => <div key={label}><dt>{label}</dt><dd className={cn('num', tone)}>{value}</dd></div>)}
      {batch.trigger_reason && <div className="wide"><dt>{t.reason}</dt><dd>{batch.trigger_reason}</dd></div>}
    </dl>
  );
}

function ItemRow({ item, t }: { item: ShallowBatchItem; t: Texts }) {
  // The excerpt is the start of a markdown summary: a heading's marks are not words.
  const excerpt = (item.shallow_summary_excerpt ?? '').replace(/^#+\s*/, '');
  return (
    <li className="d-row">
      <span className="d-what">
        <Link to={`/ecosystem/${item.repo_id}`} className="to cut">{item.repo_full_name}</Link>
        {excerpt && <small className="cut" title={excerpt}>{excerpt}</small>}
      </span>
      <StarCount stars={item.stars} />
      <span className="d-tag mute">{t.stages[item.stage_status] ?? item.stage_status}</span>
      <a href={`https://github.com/${item.repo_full_name}`} target="_blank" rel="noopener noreferrer" className="d-btn icon"
        aria-label={t.onGitHub(item.repo_full_name)} title={t.onGitHub(item.repo_full_name)}>
        <ExternalLink className="d-ic" aria-hidden="true" />
      </a>
    </li>
  );
}

/**
 * /ecosystem/batches/:batchId: one shallow scan batch: its status and answers, how far the scan got,
 * then the candidates. Progress is counted from the candidates' stages, no extra request.
 */
export function EcosystemBatchDetailPage() {
  const all = useT();
  const t = all.ecosystem;
  const { batchId } = useParams<{ batchId: string }>();
  const batchQuery = useShallowBatch(batchId ?? null);
  const itemsQuery = useShallowBatchItems(batchId ?? null);
  const { showToast, toastNode } = useToast();
  const [open, setOpen] = useState(false);
  const back = <Link to="/ecosystem/batches" className="d-crumb"><ChevronLeft aria-hidden="true" />{t.batchesTitle}</Link>;

  if (batchQuery.isLoading) return <div className="d-page">{back}<Skeleton className="h-40 w-full rounded-2xl" /></div>;
  const batch = batchQuery.data?.batch;
  if (!batch) {
    const missing = batchQuery.error instanceof ApiHttpError && batchQuery.error.status === 404;
    return (
      <div className="d-page">
        {back}
        <p role="alert" className="d-trouble">{missing || !batchQuery.error ? t.batchNotFound : all.common.loadFailed(batchQuery.error.message)}</p>
      </div>
    );
  }

  const items = itemsQuery.data?.items ?? [];
  const total = itemsQuery.data?.total ?? batch.candidates_count;
  const scanned = items.filter((item) => item.stage_status !== 'queued').length;
  const showProgress = batch.status !== 'pending_approval' && batch.status !== 'cancelled' && items.length > 0;
  const shown = open ? items : items.slice(0, ITEMS_SHOWN);
  const refresh = () => { void batchQuery.refetch(); void itemsQuery.refetch(); };

  return (
    <div className="d-page">
      {toastNode}
      {back}
      <section className="d-panel">
        <div className="d-phead">
          <h2 className="d-ttl" title={batch.id}>{t.batchOf(when(batch.created_at))}</h2>
          <BatchStatusTag status={batch.status} />
        </div>
        <div className="d-bar">
          <BatchActions batch={batch} onDone={(message) => { showToast(message, 8000); refresh(); }} />
          <button type="button" className="d-btn end" disabled={batchQuery.isFetching || itemsQuery.isFetching} onClick={refresh}>{t.refresh}</button>
        </div>
        {showProgress && (
          <div className="d-progress" role="progressbar" aria-valuemin={0} aria-valuemax={items.length} aria-valuenow={scanned}
            aria-label={t.progress(scanned, items.length)}>
            <span className="d-meta num">{t.progress(scanned, items.length)}</span>
            <span className="d-hour-bar"><i style={{ width: `${Math.round((scanned / items.length) * 100)}%` }} /></span>
          </div>
        )}
        <BatchFacts batch={batch} t={t} />
      </section>
      <section className="d-panel">
        <div className="d-bar">
          <h2 className="d-head">{t.candidateList}<i className="num">{total}</i></h2>
          {batch.status === 'pending_approval' && <span className="d-tag mute">{t.preview}</span>}
        </div>
        {itemsQuery.isLoading && <div className="d-rows">{[0, 1, 2].map((n) => <Skeleton key={n} className="h-10 w-full" />)}</div>}
        {itemsQuery.error && <p role="alert" className="d-trouble inline">{all.common.loadFailed(itemsQuery.error.message)}</p>}
        {itemsQuery.data && items.length === 0 && <p className="d-none">{batch.status === 'pending_approval' ? t.nothingToScan : t.noItems}</p>}
        {items.length > 0 && <ul className="d-rows">{shown.map((item) => <ItemRow key={item.repo_id} item={item} t={t} />)}</ul>}
        {items.length > ITEMS_SHOWN && (
          <FoldToggle open={open} onToggle={() => setOpen(!open)}>{t.moreCandidates(items.length - ITEMS_SHOWN)}</FoldToggle>
        )}
      </section>
    </div>
  );
}
