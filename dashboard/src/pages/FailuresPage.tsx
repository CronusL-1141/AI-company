import { useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { LoadingRows } from '@/components/desk/LoadingRows';
import { ProjectFilter } from '@/components/desk/ProjectFilter';
import { useAddressParam } from '@/hooks/useAddressParam';
import { useFailureEvents } from '@/api/events';
import type { Event } from '@/types';
import { useT, type Translations } from '@/i18n';
import { formatDateTime, serverTimeMs } from '@/lib/datetime';
import { categoryTag, OTHER_TAG } from '@/lib/seriesColours';
import { cn } from '@/lib/utils';

type Texts = Translations['failures'];
// Failure alchemy: what a failure was turned into.
type FailureCategory = 'antibody' | 'vaccine' | 'catalyst' | 'unknown';
const CATEGORIES: FailureCategory[] = ['antibody', 'vaccine', 'catalyst', 'unknown'];

// Each category keeps one series colour: its tag and its bar.
const CATEGORY_STYLE: Record<FailureCategory, { tag: string; bar: string }> = {
  antibody: { tag: categoryTag(1), bar: 'bg-series-1' },
  vaccine: { tag: categoryTag(4), bar: 'bg-series-4' },
  catalyst: { tag: categoryTag(7), bar: 'bg-series-7' },
  unknown: { tag: OTHER_TAG, bar: 'bg-muted-foreground' },
};
const TIME = { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' } as const;
/** A cause is counted with others by its first this many characters. */
const CAUSE_KEY = 60;

interface FailureRecord {
  id: string;
  task_title: string;
  root_cause: string;
  fix_plan: string;
  category: FailureCategory;
  agent_template: string;
  timestamp: string;
}

const text = (value: unknown) => (typeof value === 'string' ? value : '');

function toRecord(event: Event): FailureRecord {
  const d = event.data || {};
  const category = text(d.category) as FailureCategory;
  return {
    id: event.id,
    task_title: text(d.task_title) || text(d.title) || text(d.task),
    root_cause: text(d.root_cause) || text(d.reason) || text(d.error),
    fix_plan: text(d.fix_plan) || text(d.solution)
      || (Array.isArray(d.artifacts) ? d.artifacts.filter((value) => typeof value === 'string').join(', ') : ''),
    category: CATEGORIES.slice(0, 3).includes(category) ? category : 'unknown',
    agent_template: text(d.agent_template) || text(d.agent),
    timestamp: event.timestamp,
  };
}

function categoryName(t: Texts, category: FailureCategory): string {
  return { antibody: t.catAntibody, vaccine: t.catVaccine, catalyst: t.catCatalyst, unknown: t.catUnknown }[category];
}

function categoryHint(t: Texts, category: FailureCategory): string | undefined {
  return { antibody: t.antibodyDesc, vaccine: t.vaccineDesc, catalyst: t.catalystDesc, unknown: undefined }[category];
}

/** A failure as a row: the task and its cause; what fixed it and the template unfold under it. */
function FailureRow({ failure, t }: { failure: FailureRecord; t: Texts }) {
  const [open, setOpen] = useState(false);
  return (
    <li className="d-fail">
      <button type="button" className="d-row" data-failure-row aria-expanded={open} onClick={() => setOpen(!open)}>
        <span className="d-what">
          <strong className="cut">{failure.task_title || t.unknownTask}</strong>
          <small className="cut">{failure.root_cause || t.notRecorded}</small>
        </span>
        <span className={cn('d-tag', CATEGORY_STYLE[failure.category].tag)}>{categoryName(t, failure.category)}</span>
        <time className="lead num">{formatDateTime(failure.timestamp, TIME)}</time>
      </button>
      {open && (
        <dl className="d-setfacts d-fail-body">
          <div><dt>{t.colRootCause}</dt><dd>{failure.root_cause || t.notRecorded}</dd></div>
          <div><dt>{t.colFixPlan}</dt><dd>{failure.fix_plan || t.notRecorded}</dd></div>
          <div><dt>{t.colTemplate}</dt><dd>{failure.agent_template || t.notRecorded}</dd></div>
        </dl>
      )}
    </li>
  );
}

/** How the failures read split by category, and the causes met most often. */
function Spread({ failures, counts, t }: { failures: FailureRecord[]; counts: Record<FailureCategory, number>; t: Texts }) {
  const causes = new Map<string, number>();
  for (const failure of failures) {
    if (failure.root_cause) causes.set(failure.root_cause.slice(0, CAUSE_KEY), (causes.get(failure.root_cause.slice(0, CAUSE_KEY)) ?? 0) + 1);
  }
  const top = [...causes].sort((a, b) => b[1] - a[1]).slice(0, 5);
  return (
    <div className="d-sides">
      <section className="d-panel d-block" aria-label={t.categoryDistribution}>
        <h3>{t.categoryDistribution}</h3>
        {CATEGORIES.map((category) => {
          const share = Math.round((counts[category] / failures.length) * 100);
          return (
            <div key={category} className="d-share" title={categoryHint(t, category)}>
              <span className="d-meta num"><span>{categoryName(t, category)}</span><span className="end">{counts[category]} · {share}%</span></span>
              <span className="d-share-bar"><i className={CATEGORY_STYLE[category].bar} style={{ width: `${share}%` }} /></span>
            </div>
          );
        })}
      </section>
      <section className="d-panel d-block" aria-label={t.topCauses}>
        <h3>{t.topCauses}</h3>
        {top.length === 0 && <p className="d-none">{t.notRecorded}</p>}
        <ol className="d-rows">
          {top.map(([cause, count]) => (
            <li key={cause} className="d-row" title={cause}><span className="d-what cut">{cause}</span><span className="lead num">{count}</span></li>
          ))}
        </ol>
      </section>
    </div>
  );
}

/**
 * /failures: the latest task failures and their analyses, what they were turned into and why they
 * happened. Only those two records are read; tool failures are among the events, a link away.
 */
export function FailuresPage() {
  const t = useT();
  const f = t.failures;
  const [project, setProject] = useAddressParam('project');
  const [categoryParam, setCategory] = useAddressParam('category');
  const category = CATEGORIES.includes(categoryParam as FailureCategory) ? categoryParam as FailureCategory : null;
  const { data, isLoading, error } = useFailureEvents(project || undefined);

  const failures = useMemo(() => [...(data ?? [])]
    .sort((a, b) => serverTimeMs(b.timestamp) - serverTimeMs(a.timestamp)).map(toRecord), [data]);
  const counts = useMemo(() => {
    const byCategory: Record<FailureCategory, number> = { antibody: 0, vaccine: 0, catalyst: 0, unknown: 0 };
    for (const failure of failures) byCategory[failure.category] += 1;
    return byCategory;
  }, [failures]);
  const shown = category ? failures.filter((failure) => failure.category === category) : failures;
  const converted = failures.length ? Math.round(((counts.antibody + counts.vaccine) / failures.length) * 100) : 0;

  return (
    <div className="d-page d-failures">
      <div className="d-bar">
        <ProjectFilter value={project} onChange={setProject} />
        {failures.length > 0 && (
          <div className="d-faces" role="group" aria-label={f.categoryLabel}>
            <button type="button" className={cn('d-face num', !category && 'on')} aria-pressed={!category} onClick={() => setCategory('')}>
              {f.allCategories}
            </button>
            {CATEGORIES.map((key) => (
              <button key={key} type="button" className={cn('d-face num', category === key && 'on')} aria-pressed={category === key}
                title={categoryHint(f, key)} onClick={() => setCategory(key)}>
                {categoryName(f, key)}
              </button>
            ))}
          </div>
        )}
      </div>

      {isLoading && <div className="d-panel"><LoadingRows /></div>}
      {error && <p role="alert" className="d-trouble inline">{t.common.loadFailed(error.message)}</p>}
      {!isLoading && !error && failures.length === 0 && (
        <p className="d-none">{f.noFailures} <Link className="to" to="/events?type=cc.tool_failed">{f.toolFailures}</Link></p>
      )}
      {failures.length > 0 && (
        <>
          <div className="d-state d-figs">
            <dl>
              <div><dd className="num">{failures.length}</dd><dt>{f.latestRecords}</dt></div>
              <div title={f.convertedHint}><dd className="num">{converted}%</dd><dt>{f.convertedToAssets}</dt></div>
            </dl>
          </div>
          <Spread failures={failures} counts={counts} t={f} />
          <section className="d-panel d-block" aria-label={f.failureList}>
            <h3>{f.failureList}<span className="num"> {shown.length}</span></h3>
            {shown.length === 0 && <p className="d-none">{f.noneInCategory}</p>}
            <ol className="d-rows">{shown.map((failure) => <FailureRow key={failure.id} failure={failure} t={f} />)}</ol>
          </section>
          <p className="d-meta"><Link className="to" to="/events?type=cc.tool_failed">{f.toolFailures}</Link></p>
        </>
      )}
    </div>
  );
}
