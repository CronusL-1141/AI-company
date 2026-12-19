import { useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { ChevronLeft, X } from 'lucide-react';
import { repoSummary, StarCount } from '@/components/ecosystem/RepoCard';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Skeleton } from '@/components/ui/skeleton';
import { useEcosystemProfiles, useLifecycleRequestBatch, stageBadgeClass, type EcosystemRepoListItem } from '@/api/ecosystem';
import { useT } from '@/i18n';
import { cn } from '@/lib/utils';

const CANDIDATES_READ = 50;
const TOPICS_SHOWN = 5;

/** Whether a repository carries every tag, as a topic or in its name, description or summary (as the list gives them). */
function carriesAll(repo: EcosystemRepoListItem, tags: string[]): boolean {
  const topics = (repo.topics ?? []).map((topic) => topic.toLowerCase());
  const text = `${repo.repo_full_name} ${repo.description_excerpt ?? ''} ${repo.one_line_summary ?? ''}`.toLowerCase();
  return tags.every((tag) => topics.includes(tag.toLowerCase()) || text.includes(tag.toLowerCase()));
}

/**
 * /ecosystem/research: find the repositories a change to the system should study, and send the
 * picked number of them for an architecture analysis.
 *
 * The service picks which repositories by the tags, the stars and the number picked; it is told the
 * number, not the ids, so the result names the repositories it sent.
 */
export function EcosystemResearchPage() {
  const t = useT().ecosystem;
  const [goal, setGoal] = useState('');
  const [tagInput, setTagInput] = useState('');
  const [tags, setTags] = useState<string[]>([]);
  const [minStars, setMinStars] = useState(1000);
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const [sent, setSent] = useState<{ count: number; names: string[] } | null>(null);
  // The service matches one topic; the words typed so far go as a keyword.
  const filters = useMemo(() => ({
    keyword: tagInput.trim(), topic: tags[0] ?? '', minStars, limit: CANDIDATES_READ, isActive: true as boolean | null,
  }), [tagInput, tags, minStars]);
  const { data, isLoading, error } = useEcosystemProfiles(filters);
  const candidates = useMemo(() => (data?.profiles ?? []).filter((repo) => carriesAll(repo, tags)), [data, tags]);
  const dispatch = useLifecycleRequestBatch();

  const addTag = (value: string) => {
    const tag = value.trim();
    if (!tag || tags.includes(tag)) return;
    setTags([...tags, tag]);
    setTagInput('');
  };
  const toggle = (id: string) => {
    const next = new Set(picked);
    if (!next.delete(id)) next.add(id);
    setPicked(next);
  };
  const send = () => {
    setSent(null);
    dispatch.mutate({ tags, min_stars: minStars, limit: picked.size, research_goal: goal }, {
      onSuccess: (res) => {
        setSent({ count: res.dispatched, names: res.intents.map((intent) => intent.repo_full_name) });
        setPicked(new Set());
      },
    });
  };

  return (
    <div className="d-page">
      <Link to="/ecosystem" className="d-crumb"><ChevronLeft aria-hidden="true" />{t.back}</Link>
      <section className="d-panel d-form">
        <div className="grid gap-1.5">
          <Label htmlFor="research-goal">{t.goal}</Label>
          <Input id="research-goal" placeholder={t.goalPlaceholder} value={goal} onChange={(e) => setGoal(e.target.value)} />
        </div>
        <div className="grid gap-1.5">
          <Label htmlFor="tag-input">{t.tags}</Label>
          <div className="d-tags-in">
            {tags.map((tag) => (
              <button key={tag} type="button" className="d-tag mute" aria-label={t.removeTag(tag)} onClick={() => setTags(tags.filter((x) => x !== tag))}>
                {tag}<X className="h-3 w-3" aria-hidden="true" />
              </button>
            ))}
            <input id="tag-input" value={tagInput} placeholder={tags.length === 0 ? t.tagsPlaceholder : t.tagsMore}
              onChange={(e) => setTagInput(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter') { e.preventDefault(); addTag(tagInput); } }} />
          </div>
        </div>
        <div className="grid gap-1.5 max-w-xs">
          <Label htmlFor="min-stars">{t.minStars}</Label>
          <Input id="min-stars" type="number" min={0} step={500} value={minStars}
            onChange={(e) => setMinStars(Math.max(0, Number(e.target.value) || 0))} />
        </div>
      </section>

      <section className="d-panel">
        <div className="d-bar">
          <h2 className="d-head">{t.candidatesTitle}{data && <i className="num">{candidates.length}</i>}</h2>
          {picked.size > 0 && <span className="d-tag ok">{t.picked(picked.size)}</span>}
          <button type="button" className="d-btn solid end" disabled={picked.size === 0 || tags.length === 0 || dispatch.isPending}
            title={tags.length === 0 ? t.needTag : undefined} onClick={send}>
            {dispatch.isPending ? t.dispatching : t.dispatch(picked.size)}
          </button>
        </div>
        {dispatch.error && <p role="alert" className="d-trouble inline">{t.dispatchFailed(dispatch.error.message)}</p>}
        {sent && <p role="status" className="d-done">{t.dispatched(sent.count, sent.names.join(', '))}</p>}
        {isLoading && <div className="d-rows">{[0, 1, 2, 3].map((n) => <Skeleton key={n} className="h-16 w-full" />)}</div>}
        {error && <p role="alert" className="d-trouble inline">{t.loadFailed(error.message)}</p>}
        {data && candidates.length === 0 && <p className="d-none">{tags.length === 0 ? t.startWithTag : t.noCandidates}</p>}
        {candidates.length > 0 && (
          <ul className="d-list">
            {candidates.map((repo) => {
              const stage = repo.stage_status ?? 'queued';
              const on = picked.has(repo.id);
              return (
                <li key={repo.id} className={cn('d-list-item', on && 'on')}>
                  <label className="d-pick">
                    <input type="checkbox" className="accent-primary" checked={on} onChange={() => toggle(repo.id)} aria-label={t.pick(repo.repo_full_name)} />
                    <span className="d-what">
                      <span className="d-brief-top">
                        <strong>{repo.repo_full_name}</strong>
                        <span className={cn('d-tag border', stageBadgeClass(stage))}>{t.stages[stage] ?? stage}</span>
                        <StarCount stars={repo.stars} />
                        {repo.language && <span className="sub">{repo.language}</span>}
                      </span>
                      <span className="d-repo-sum">{repoSummary(repo) ?? t.noSummary}</span>
                      {(repo.topics ?? []).length > 0 && (
                        <span className="d-repo-topics">{repo.topics!.slice(0, TOPICS_SHOWN).map((topic) => <span key={topic} className="d-tag mute">{topic}</span>)}</span>
                      )}
                    </span>
                  </label>
                </li>
              );
            })}
          </ul>
        )}
      </section>
    </div>
  );
}
