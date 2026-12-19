import { useEffect, useMemo, useRef, useState } from 'react';
import { ChevronDown, Search, Tag } from 'lucide-react';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import type { EcosystemFilters, EcosystemFacetCounts } from '@/api/ecosystem';
import { useT, type Translations } from '@/i18n';
import { cn } from '@/lib/utils';

type Texts = Translations['ecosystem'];

const STARS = [0, 100, 1000, 5000, 15000, 50000];
const RESEARCHED = 'architecture_done,debated,referenced,integrated';
const ALL = '__all__';
/** Topics the picker offers: the most used ones (there are thousands). */
const TOPIC_OPTIONS = 50;

function starsLabel(value: number, t: Texts): string {
  if (value === 0) return t.anyStars;
  return `≥ ${value >= 1000 ? `${value / 1000}k` : value}`;
}

/** The topic picker's own label: all, the one picked, or how many. */
function topicsLabel(selected: string[], t: Texts): string {
  if (selected.length === 0) return t.topicsAll;
  if (selected.length === 1) return selected[0];
  return t.topicsPicked(selected.length);
}

/**
 * The list's filters in one line: words, topics (several), stars, research stage, deleted only,
 * and how many repositories the list shows of how many.
 */
export function FilterBar({ filters, onChange, shown, total, facetCounts }: {
  filters: EcosystemFilters;
  onChange: (next: EcosystemFilters) => void;
  /** How many the list shows, after its own filtering of the page. */
  shown: number;
  /** How many the service has for these filters. */
  total: number | undefined;
  facetCounts?: EcosystemFacetCounts;
}) {
  const t = useT().ecosystem;
  const update = (patch: Partial<EcosystemFilters>) => onChange({ ...filters, ...patch });
  const selectedTopics = filters.topics ?? [];
  const onlyDeleted = filters.isDeleted === true;
  const minStars = filters.minStars ?? 0;
  const filtered = Boolean(filters.keyword || filters.topic || selectedTopics.length > 0 || minStars > 0 || filters.stageStatus || onlyDeleted);
  const topicOptions = useMemo(() => Object.entries(facetCounts?.topics ?? {})
    .sort(([, a], [, b]) => b - a).slice(0, TOPIC_OPTIONS), [facetCounts]);
  const stages: Array<[string, string, string]> = [
    ['queued', t.stageQueued, t.stageQueuedHint],
    ['shallow_done', t.stageShallow, t.stageShallowHint],
    [RESEARCHED, t.stageResearched, t.stageResearchedHint],
  ];
  return (
    <div className="d-bar">
      <label className="d-search">
        <Search aria-hidden="true" />
        <input type="search" value={filters.keyword ?? ''} placeholder={t.search} aria-label={t.search}
          onChange={(event) => update({ keyword: event.target.value })} />
      </label>
      <TopicsMultiSelect options={topicOptions} selected={selectedTopics} t={t}
        onChange={(next) => update({ topics: next.length > 0 ? next : undefined })} />
      <Select value={String(minStars)} onValueChange={(value) => update({ minStars: Number(value) })}>
        <SelectTrigger size="sm" aria-label={t.starsLabel}><SelectValue /></SelectTrigger>
        <SelectContent>
          {STARS.map((value) => <SelectItem key={value} value={String(value)}>{starsLabel(value, t)}</SelectItem>)}
        </SelectContent>
      </Select>
      <Select value={filters.stageStatus || ALL} onValueChange={(value) => update({ stageStatus: !value || value === ALL ? '' : value })}>
        <SelectTrigger size="sm" aria-label={t.stageLabel}><SelectValue /></SelectTrigger>
        <SelectContent>
          <SelectItem value={ALL}>{t.stageAll}</SelectItem>
          {stages.map(([value, label, hint]) => <SelectItem key={value} value={value} label={label}><span title={hint}>{label}</span></SelectItem>)}
        </SelectContent>
      </Select>
      <label className="d-meta d-switch" title={t.onlyDeletedHint}>
        <input type="checkbox" checked={onlyDeleted} className="accent-primary"
          onChange={(event) => update({ isDeleted: event.target.checked ? true : undefined })} />
        {t.onlyDeleted}
      </label>
      {filtered && <button type="button" className="d-btn" onClick={() => onChange({ limit: filters.limit, facetCounts: filters.facetCounts })}>{t.clearFilters}</button>}
      {total !== undefined && (filtered || shown !== total) && <span className="d-meta num end">{t.count(shown, total)}</span>}
    </div>
  );
}

/** A topic picker of several, with the count of each and a search of its own. */
function TopicsMultiSelect({ options, selected, onChange, t }: {
  options: [string, number][];
  selected: string[];
  onChange: (next: string[]) => void;
  t: Texts;
}) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const rootRef = useRef<HTMLDivElement>(null);
  // A press outside closes it.
  useEffect(() => {
    if (!open) return;
    const onPress = (event: MouseEvent) => {
      if (!rootRef.current?.contains(event.target as Node)) setOpen(false);
    };
    window.addEventListener('mousedown', onPress);
    return () => window.removeEventListener('mousedown', onPress);
  }, [open]);
  const needle = query.trim().toLowerCase();
  const shown = needle ? options.filter(([name]) => name.toLowerCase().includes(needle)) : options;
  const toggle = (topic: string) => onChange(selected.includes(topic) ? selected.filter((x) => x !== topic) : [...selected, topic]);
  return (
    <div ref={rootRef} className="relative">
      <button type="button" className="d-btn" aria-label={t.topicsLabel} aria-expanded={open} onClick={() => setOpen((v) => !v)}>
        <Tag className="d-ic" aria-hidden="true" /><span className="cut">{topicsLabel(selected, t)}</span><ChevronDown className="d-ic" aria-hidden="true" />
      </button>
      {open && (
        <div className="d-pop">
          <input autoFocus value={query} placeholder={t.topicsSearch} aria-label={t.topicsSearch} onChange={(event) => setQuery(event.target.value)} />
          {selected.length > 0 && (
            <p className="d-meta text-xs"><span>{t.topicsChosen(selected.length)}</span>
              <button type="button" className="to end" onClick={() => onChange([])}>{t.topicsClear}</button></p>
          )}
          <div className="d-pop-list">
            {shown.length === 0 && <p className="d-none">{t.topicsNone}</p>}
            {shown.map(([topic, count]) => (
              <button key={topic} type="button" className={cn('d-row', selected.includes(topic) && 'on')}
                aria-pressed={selected.includes(topic)} onClick={() => toggle(topic)}>
                <span className="d-what cut">{topic}</span><span className="num sub">{count}</span>
              </button>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
