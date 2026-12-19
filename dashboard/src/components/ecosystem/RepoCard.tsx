// A repository's card in the list, and the parts of it the repository page and the candidate list reuse.
import { Link } from 'react-router-dom';
import { Star } from 'lucide-react';
import type { EcosystemRepoListItem, EcosystemRepoProfile } from '@/api/ecosystem';
import { useRetryFailedRepo, TOPIC_COLOR_PALETTE } from '@/api/ecosystem';
import { useT, type Translations } from '@/i18n';
import { serverTimeMs } from '@/lib/datetime';
import { cn } from '@/lib/utils';

type Texts = Translations['ecosystem'];

/** Topics a card shows before "+N". */
const TOPICS_SHOWN = 4;

/** 1234 -> 1.2k, 1234567 -> 1.2M. */
export function formatStars(stars: number): string {
  if (stars >= 1_000_000) return `${(stars / 1_000_000).toFixed(1)}M`;
  if (stars >= 1_000) return `${(stars / 1_000).toFixed(1)}k`;
  return String(stars);
}

/** The words a repository has: the list's short ones, and on its own page the long ones too. */
type RepoWords = Pick<EcosystemRepoListItem, 'one_line_summary' | 'description_excerpt'>
  & Partial<Pick<EcosystemRepoProfile, 'shallow_summary' | 'description'>>;

/** What a repository is for, in the best words there are: its shallow scan, its summary, its description. */
export function repoSummary(repo: RepoWords): string | null {
  return repo.shallow_summary || repo.one_line_summary || repo.description_excerpt || repo.description || null;
}

/** A repository's stars; `compact` writes 1.2k, the exact count on hover. */
export function StarCount({ stars, compact = false }: { stars: number; compact?: boolean }) {
  return (
    <span className="d-repo-star num" title={compact ? stars.toLocaleString() : undefined}>
      <Star aria-hidden="true" />{compact ? formatStars(stars) : stars.toLocaleString()}
    </span>
  );
}

function daysSince(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const then = serverTimeMs(iso);
  if (Number.isNaN(then)) return null;
  return Math.floor((Date.now() - then) / 86_400_000);
}

/** Whether a repository's fetch is failing: its stage failed, or three fetches in a row did. */
export function fetchFailing(repo: Pick<EcosystemRepoListItem, 'stage_status' | 'fetch_failure_count'>): boolean {
  return (repo.stage_status ?? 'queued').endsWith('_failed') || (repo.fetch_failure_count ?? 0) >= 3;
}

/**
 * Clears a failing repository's failure count and last error; whether a later shallow scan picks it
 * is the queue's to decide. Done, it says so through `onDone`; refused, the reason stays beside the button.
 */
function RetryButton({ repoId, onDone, t }: { repoId: string; onDone: (message: string) => void; t: Texts }) {
  const retry = useRetryFailedRepo();
  return (
    <>
      <button type="button" className="d-btn" disabled={retry.isPending || retry.isSuccess}
        onClick={() => retry.mutate(repoId, { onSuccess: () => onDone(t.retryDone) })}>
        {retry.isSuccess ? t.retried : t.retry}
      </button>
      {retry.isError && <p role="alert" className="d-trouble inline">{t.retryFailed(retry.error.message)}</p>}
    </>
  );
}

/** A failing fetch: how many times and the last error, with the retry beside it. */
export function FetchFailure({ repo, onDone }: {
  repo: Pick<EcosystemRepoListItem, 'id' | 'fetch_failure_count' | 'last_fetch_error'>;
  onDone: (message: string) => void;
}) {
  const t = useT().ecosystem;
  return (
    <div className="d-repo-fail">
      <span className="d-what">
        <strong>{t.fetchFailed} · {t.failures(repo.fetch_failure_count ?? 0)}</strong>
        {repo.last_fetch_error && <small className="cut" title={repo.last_fetch_error}>{repo.last_fetch_error}</small>}
      </span>
      <RetryButton repoId={repo.id} onDone={onDone} t={t} />
    </div>
  );
}

/**
 * One repository of the list: its name opens its page (the whole card does), then stars, language,
 * the summary, its topics coloured by their rank across the ecosystem, and how fresh it is.
 */
export function RepoCard({ repo, topicRankMap, onDone }: {
  repo: EcosystemRepoListItem;
  /** Each topic's rank across the ecosystem (facet counts): the colour follows the rank, not the card. */
  topicRankMap?: Record<string, number>;
  /** Says a retry went through, in the page's one live region. */
  onDone: (message: string) => void;
}) {
  const t = useT().ecosystem;
  const lastCommitDays = daysSince(repo.last_commit_at);
  const quiet = lastCommitDays !== null && lastCommitDays > 180 && !repo.is_archived;
  const summary = repoSummary(repo) ?? t.noSummary;
  const researchCount = repo.research_count ?? 0;
  const failing = fetchFailing(repo);
  const topics = repo.topics ?? [];
  return (
    <li className={cn('d-repo', failing && 'bad')}>
      <header>
        <Link to={`/ecosystem/${repo.id}`} className="d-repo-link cut" aria-label={t.open(repo.repo_full_name)}>{repo.repo_full_name}</Link>
        <StarCount stars={repo.stars} compact />
      </header>
      {(repo.language || researchCount > 0 || repo.is_deleted || repo.is_private_now) && (
        <p className="d-meta text-xs">
          {repo.language && <span>{repo.language}</span>}
          {researchCount > 0 && <span className="d-tag ok" title={t.researchedHint(researchCount)}>{t.researched(researchCount)}</span>}
          {repo.is_deleted && <span className="d-tag bad">{t.deleted}</span>}
          {repo.is_private_now && <span className="d-tag bad">{t.madePrivate}</span>}
        </p>
      )}
      <p className="d-repo-sum">{summary}</p>
      {failing && <FetchFailure repo={repo} onDone={onDone} />}
      {topics.length > 0 && (
        <p className="d-repo-topics">
          {topics.slice(0, TOPICS_SHOWN).map((topic, index) => {
            const rank = topicRankMap?.[topic] ?? index;
            return <span key={topic} className={cn('d-tag', TOPIC_COLOR_PALETTE[rank % TOPIC_COLOR_PALETTE.length])}>{topic}</span>;
          })}
          {topics.length > TOPICS_SHOWN && <span className="sub" title={topics.slice(TOPICS_SHOWN).join(', ')}>+{topics.length - TOPICS_SHOWN}</span>}
        </p>
      )}
      <p className="d-meta text-xs d-repo-foot">
        {lastCommitDays !== null && <span>{lastCommitDays === 0 ? t.today : t.daysAgo(lastCommitDays)}</span>}
        {repo.is_archived && <span className="warn">{t.archived}</span>}
        {quiet && <span className="warn" title={t.quietHint}>{t.quiet}</span>}
        {repo.needs_deep_review && !failing && <span className="end">{t.needsReview}</span>}
      </p>
    </li>
  );
}
