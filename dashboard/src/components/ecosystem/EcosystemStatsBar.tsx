import { useMemo } from 'react';
import { Tally } from '@/components/desk/Tally';
import type { EcosystemRepoListItem, EcosystemFacetCounts } from '@/api/ecosystem';
import { TOPIC_COLOR_PALETTE } from '@/api/ecosystem';
import { useT } from '@/i18n';
import { serverTimeMs } from '@/lib/datetime';
import { cn } from '@/lib/utils';

/** Topics shown as the ecosystem's most used. */
const TOP_TOPICS = 8;
const RESEARCHED = ['architecture_done', 'debated', 'referenced', 'integrated'] as const;

/**
 * The ecosystem in four numbers, then its most used topics; a topic pressed narrows the list to it.
 *
 * - Repositories: the service's total for the filters (it is not cut by the page size).
 * - Awaiting a shallow scan and researched: the stage facets, over every repository.
 * - Archived: the repositories of this page archived on GitHub or marked of no value by hand (the
 *   last activity status; without it, archived or no commit for a year).
 */
export function EcosystemStatsBar({ allProfiles, facetCounts, total, topics, onTopic }: {
  /** The page's repositories, before the list's own filtering. */
  allProfiles: EcosystemRepoListItem[];
  facetCounts?: EcosystemFacetCounts;
  total?: number;
  /** The topics the list is narrowed to. */
  topics: string[];
  onTopic: (topic: string) => void;
}) {
  const t = useT().ecosystem;
  const stats = useMemo(() => {
    const stage = facetCounts?.stage;
    const queued = stage ? stage.queued ?? 0 : allProfiles.filter((p) => (p.stage_status ?? 'queued') === 'queued').length;
    const researched = stage ? RESEARCHED.reduce((sum, key) => sum + (stage[key] ?? 0), 0) : null;
    const now = Date.now();
    const hasStatus = allProfiles.some((p) => p.last_active_status != null);
    const archived = allProfiles.filter((p) => (hasStatus
      ? p.last_active_status === 'archived' || p.last_active_status === 'manual_archived'
      : p.is_archived || (p.last_commit_at !== null && (now - serverTimeMs(p.last_commit_at)) / 86_400_000 > 365))).length;
    return { total: total ?? allProfiles.length, queued, researched, archived };
  }, [allProfiles, facetCounts, total]);
  const top = useMemo(() => Object.entries(facetCounts?.topics ?? {})
    .filter(([, n]) => n > 0).sort(([, a], [, b]) => b - a).slice(0, TOP_TOPICS), [facetCounts]);
  return (
    <>
      <Tally label={t.figures} items={[
        { key: 'total', label: t.figTotal, value: stats.total, hint: t.figTotalHint },
        { key: 'queued', label: t.figQueued, value: stats.queued, hint: t.figQueuedHint },
        { key: 'researched', label: t.figResearched, value: stats.researched, hint: t.figResearchedHint },
        { key: 'archived', label: t.figArchived, value: stats.archived, hint: t.figArchivedHint, tone: stats.archived ? 'warn' : undefined },
      ]} />
      {top.length > 0 && (
        <p className="d-repo-topics" aria-label={t.hotTopics}>
          <span className="sub">{t.hotTopics}</span>
          {top.map(([topic, n], index) => (
            <button key={topic} type="button" aria-pressed={topics.includes(topic)} onClick={() => onTopic(topic)}
              className={cn('d-tag d-topic', TOPIC_COLOR_PALETTE[index % TOPIC_COLOR_PALETTE.length])}>
              {topic}<span className="num">{n}</span>
            </button>
          ))}
        </p>
      )}
    </>
  );
}
