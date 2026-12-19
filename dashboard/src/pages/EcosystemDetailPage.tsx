import { Link, useParams, useSearchParams } from 'react-router-dom';
import { ChevronLeft, ExternalLink } from 'lucide-react';
import { Skeleton } from '@/components/ui/skeleton';
import { useEcosystemRepoFull, useScanHistory, stageBadgeClass, type EcosystemDeepReview, type EcosystemRepoProfile } from '@/api/ecosystem';
import { ApiHttpError } from '@/api/client';
import { CapabilityTags } from '@/components/ecosystem/CapabilityTags';
import { DeepReviewSection } from '@/components/ecosystem/DeepReviewSection';
import { RelationsSection } from '@/components/ecosystem/RelationsSection';
import { ScanHistoryTimeline } from '@/components/ecosystem/ScanHistoryTimeline';
import { FetchFailure, fetchFailing, repoSummary, StarCount } from '@/components/ecosystem/RepoCard';
import { useToast } from '@/components/shared/useToast';
import { useT } from '@/i18n';
import { formatDate as formatDateOnly, serverTimeMs } from '@/lib/datetime';
import { withParam } from '@/lib/searchParams';
import { cn } from '@/lib/utils';

const REVIEW_TONE: Record<string, string> = { completed: 'ok', running: 'warn', failed: 'bad', skipped: 'warn', pending: 'mute' };
const ADVICE_TONE: Record<string, string> = { integrate: 'ok', adopt: 'ok', hold: 'warn', skip: 'warn', avoid: 'bad' };
const HISTORY_LIMIT = 50;

function latestOf(reviews: EcosystemDeepReview[]): EcosystemDeepReview | null {
  return reviews.length > 0 ? [...reviews].sort((a, b) => serverTimeMs(b.created_at) - serverTimeMs(a.created_at))[0] : null;
}

/** The repository's name, stars, stage and review, its links, what it is for, and a failing fetch. */
function RepoHead({ repo, latest, stage, onDone }: {
  repo: EcosystemRepoProfile;
  latest: EcosystemDeepReview | null;
  stage: string;
  onDone: (message: string) => void;
}) {
  const t = useT().ecosystem;
  const failing = fetchFailing({ ...repo, stage_status: stage });
  const advice = latest?.integration_recommendation;
  return (
    <section className={cn('d-panel', failing && 'bad')}>
      <div className="d-phead">
        <h2 className="d-ttl">{repo.repo_full_name}</h2>
        <StarCount stars={repo.stars} />
      </div>
      <p className="d-meta">
        <span className={cn('d-tag border', stageBadgeClass(stage))}>{t.stages[stage] ?? stage}</span>
        {repo.is_archived && <span className="d-tag warn">{t.archived}</span>}
        {repo.is_deleted && <span className="d-tag bad">{t.repoDeleted}</span>}
        {repo.is_private_now && <span className="d-tag bad">{t.madePrivate}</span>}
        {/* The stage above already is the latest review's stage; a review without one says its status. */}
        {latest && !latest.stage_status && <span className={cn('d-tag', REVIEW_TONE[latest.status] ?? 'mute')}>
          {t.review(t.reviewStatus[latest.status] ?? latest.status)}</span>}
        {advice && <span className={cn('d-tag', ADVICE_TONE[advice] ?? 'mute')}>{t.advice(t.recommendations[advice] ?? advice)}</span>}
        <a className="to" href={`https://github.com/${repo.repo_full_name}`} target="_blank" rel="noopener noreferrer">
          GitHub <ExternalLink className="inline h-3 w-3" aria-hidden="true" /></a>
        {repo.homepage && <a className="to" href={repo.homepage} target="_blank" rel="noopener noreferrer">
          {t.homepage} <ExternalLink className="inline h-3 w-3" aria-hidden="true" /></a>}
      </p>
      <p className="d-brief-text">{repoSummary(repo) ?? t.noSummary}</p>
      {failing && <FetchFailure repo={repo} onDone={onDone} />}
    </section>
  );
}

/** Who owns it, its language and dates, its topics and its own description. */
function RepoFacts({ repo }: { repo: EcosystemRepoProfile }) {
  const t = useT().ecosystem;
  const date = (iso: string | null | undefined) => formatDateOnly(iso, { year: 'numeric', month: '2-digit', day: '2-digit' }, t.unknownDate);
  const lastScan = [repo.last_shallow_refreshed_at, repo.last_scanned_at].filter((v): v is string => Boolean(v))
    .sort((a, b) => serverTimeMs(b) - serverTimeMs(a))[0] ?? null;
  const facts: Array<[string, string]> = [
    [t.owner, repo.owner],
    [t.language, repo.language ?? t.noLanguage],
    [t.lastCommit, date(repo.last_commit_at)],
    ...(repo.pushed_at ? [[t.lastPush, date(repo.pushed_at)] as [string, string]] : []),
    [t.lastScan, date(lastScan)],
    [t.firstSeen, date(repo.first_seen_at)],
  ];
  return (
    <section className="d-panel">
      <dl className="d-facts">
        {facts.map(([label, value]) => <div key={label}><dt>{label}</dt><dd className="num">{value}</dd></div>)}
      </dl>
      {(repo.topics ?? []).length > 0 && (
        <div className="d-repo-topics" aria-label={t.topics}>
          <span className="sub">{t.topics}</span>
          {repo.topics.map((topic) => <span key={topic} className="d-tag mute">{topic}</span>)}
        </div>
      )}
      {repo.description && <p className="d-brief-text sub" aria-label={t.description}>{repo.description}</p>}
    </section>
  );
}

/**
 * /ecosystem/:repoId: one repository. Its name, stage and what it does first, then its facts and
 * the deep record; the scans and research it went through are on a second tab, read when opened.
 * One request reads the whole record by id.
 */
export function EcosystemDetailPage() {
  const all = useT();
  const t = all.ecosystem;
  const { repoId } = useParams<{ repoId: string }>();
  const [search, setSearch] = useSearchParams();
  const tab = search.get('tab') === 'history' ? 'history' : 'overview';
  const full = useEcosystemRepoFull(repoId ?? null);
  const history = useScanHistory(tab === 'history' ? repoId ?? null : null, HISTORY_LIMIT);
  const { showToast, toastNode } = useToast();
  const back = <Link to="/ecosystem" className="d-crumb"><ChevronLeft aria-hidden="true" />{t.back}</Link>;

  if (full.isLoading) {
    return <div className="d-page">{back}<Skeleton className="h-32 w-full rounded-2xl" /><Skeleton className="h-48 w-full rounded-2xl" /></div>;
  }
  const repo = full.data?.profile;
  if (!repo) {
    const missing = full.error instanceof ApiHttpError && full.error.status === 404;
    return (
      <div className="d-page">
        {back}
        <p role="alert" className="d-trouble">{missing || !full.error ? t.notFound : all.common.loadFailed(full.error.message)}</p>
      </div>
    );
  }

  const record = full.data!;
  const latest = latestOf(record.deep_reviews);
  const tabs: Array<['overview' | 'history', string]> = [['overview', t.tabOverview], ['history', t.tabHistory]];

  return (
    <div className="d-page">
      {toastNode}
      {back}
      <RepoHead repo={repo} latest={latest} stage={latest?.stage_status || repo.stage_status || 'queued'} onDone={showToast} />

      <nav className="d-faces" aria-label={repo.repo_full_name}>
        {tabs.map(([key, label]) => (
          <button key={key} type="button" className={cn('d-face', tab === key && 'on')} aria-pressed={tab === key}
            onClick={() => setSearch(withParam('tab', key === 'overview' ? '' : key), { replace: true })}>
            {label}{key === 'history' && history.data && history.data.total > 0 && <i className="num">{history.data.total}</i>}
          </button>
        ))}
      </nav>

      {tab === 'overview' && <>
        <RepoFacts repo={repo} />
        <h2 className="d-head">{t.deepArchive}</h2>
        <CapabilityTags tags={record.tags} />
        <DeepReviewSection reviews={record.deep_reviews} shallowSummary={repo.shallow_summary} />
        <RelationsSection outgoing={record.relations_from} incoming={record.relations_to} currentRepoFullName={repo.repo_full_name} />
      </>}

      {tab === 'history' && <>
        {history.isLoading && <Skeleton className="h-48 w-full rounded-2xl" />}
        {history.error && <p role="alert" className="d-trouble inline">{all.common.loadFailed(history.error.message)}</p>}
        {history.data && <ScanHistoryTimeline entries={history.data.entries} />}
      </>}
    </div>
  );
}
