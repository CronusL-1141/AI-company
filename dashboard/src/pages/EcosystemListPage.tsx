import { useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { Skeleton } from '@/components/ui/skeleton';
import { useEcosystemProfiles, type EcosystemFilters, type EcosystemRepoProfile } from '@/api/ecosystem';
import { RepoCard } from '@/components/ecosystem/RepoCard';
import { FilterBar } from '@/components/ecosystem/FilterBar';
import { EcosystemStatsBar } from '@/components/ecosystem/EcosystemStatsBar';
import { RecentScanRunsBar } from '@/components/ecosystem/RecentScanRunsBar';
import { EcosystemProjectFilter } from '@/components/ecosystem/EcosystemProjectFilter';
import { useToast } from '@/components/shared/useToast';
import { useProject } from '@/context/ProjectContext';
import { useT, type Translations } from '@/i18n';

const PAGE_SIZE = 100;

/** The page's repositories narrowed by the words and topics; topics match when any one is shared. */
function narrow(profiles: EcosystemRepoProfile[], keyword: string, topics: string[]): EcosystemRepoProfile[] {
  const q = keyword.toLowerCase();
  if (!q && topics.length === 0) return profiles;
  return profiles.filter((p) => {
    if (q && ![p.repo_full_name, p.owner ?? '', p.name, p.description ?? p.description_excerpt ?? '', p.one_line_summary ?? '']
      .some((text) => text.toLowerCase().includes(q))) return false;
    return topics.length === 0 || topics.some((topic) => (p.topics ?? []).includes(topic));
  });
}

/** What an empty list says next: the filters, an empty project, or nothing scanned yet. */
function emptyHint(t: Translations['ecosystem'], filtered: boolean, projectId: string | null): string {
  if (filtered) return t.emptyFiltered;
  if (projectId) return t.emptyProject;
  return t.noScans;
}

/**
 * /ecosystem: the open-source repositories this project follows. First the four numbers and the
 * latest scan, then the repositories, a page of a hundred at a time.
 *
 * The project picker here is the ecosystem's own (each project follows its own repositories); it
 * does not belong in the global header.
 */
export function EcosystemListPage() {
  const all = useT();
  const t = all.ecosystem;
  const { projectId } = useProject();
  const [page, setPage] = useState(1);
  const [filters, setFilters] = useState<EcosystemFilters>({ limit: PAGE_SIZE, facetCounts: true });
  const { showToast, toastNode } = useToast();
  const changeFilters = (next: EcosystemFilters) => {
    setFilters(next);
    setPage(1);
  };
  const toggleTopic = (topic: string) => {
    const topics = filters.topics ?? [];
    const next = topics.includes(topic) ? topics.filter((x) => x !== topic) : [...topics, topic];
    changeFilters({ ...filters, topics: next.length > 0 ? next : undefined });
  };

  const { data, isLoading, error } = useEcosystemProfiles({ ...filters, offset: (page - 1) * PAGE_SIZE });
  const profiles = useMemo(() => data?.profiles ?? [], [data]);
  const shown = useMemo(() => narrow(profiles, filters.keyword ?? '', filters.topics ?? []), [profiles, filters.keyword, filters.topics]);
  // A topic's colour follows its rank across the ecosystem, the same on every card and in the top topics.
  const topicRankMap = useMemo(() => Object.fromEntries(Object.entries(data?.facet_counts?.topics ?? {})
    .sort(([, a], [, b]) => b - a).map(([topic], index) => [topic, index])), [data?.facet_counts?.topics]);
  const total = data?.total ?? 0;
  const pages = Math.ceil(total / PAGE_SIZE);
  const filtered = Boolean(filters.keyword || (filters.topics ?? []).length > 0 || filters.minStars || filters.stageStatus || filters.isDeleted);

  return (
    <div className="d-page">
      {toastNode}
      <div className="d-bar">
        <EcosystemProjectFilter />
        <span className="end" />
        <Link to="/ecosystem/batches" className="d-btn">{t.batches}</Link>
        <Link to="/ecosystem/research" className="d-btn">{t.research}</Link>
      </div>
      <section className="d-panel" aria-label={t.figures}>
        {data && <EcosystemStatsBar allProfiles={profiles} facetCounts={data.facet_counts} total={data.total}
          topics={filters.topics ?? []} onTopic={toggleTopic} />}
        <RecentScanRunsBar />
      </section>
      <section className="d-panel">
        <FilterBar filters={filters} onChange={changeFilters} shown={shown.length} total={data?.total} facetCounts={data?.facet_counts} />
        {isLoading && <div className="d-repos">{Array.from({ length: 8 }, (_, n) => <Skeleton key={n} className="h-40 rounded-xl" />)}</div>}
        {error && <p role="alert" className="d-trouble inline">{t.loadFailed(error.message)}</p>}
        {data && shown.length === 0 && (
          <p className="d-none">{t.empty} · {emptyHint(t, filtered, projectId)}</p>
        )}
        {shown.length > 0 && (
          <ul className="d-repos">
            {shown.map((repo) => <RepoCard key={repo.id} repo={repo} topicRankMap={topicRankMap} onDone={showToast} />)}
          </ul>
        )}
        {pages > 1 && (
          <nav className="d-bar d-pager" aria-label={t.pageOf(page, pages)}>
            <span className="d-meta num">{t.range((page - 1) * PAGE_SIZE + 1, Math.min(page * PAGE_SIZE, total), total)}</span>
            <span className="end d-meta num">{t.pageOf(page, pages)}</span>
            <button type="button" className="d-btn" disabled={page === 1} onClick={() => setPage(page - 1)}>{all.common.previous}</button>
            <button type="button" className="d-btn" disabled={!data?.has_more} onClick={() => setPage(page + 1)}>{all.common.next}</button>
          </nav>
        )}
      </section>
    </div>
  );
}
