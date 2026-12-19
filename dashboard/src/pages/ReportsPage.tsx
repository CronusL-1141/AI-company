import { useMemo, useRef, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { ChevronLeft, Search } from 'lucide-react';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { Skeleton } from '@/components/ui/skeleton';
import { REPORTS_MOST, useReportDetail, useReports, type ReportMeta } from '@/api/reports';
import { useProjects } from '@/api/projects';
import { PHONE, useMedia } from '@/hooks/useMedia';
import { useT, type Translations } from '@/i18n';
import { calendarDate } from '@/lib/datetime';
import { withParam } from '@/lib/searchParams';
import { categoryTag, OTHER_TAG } from '@/lib/seriesColours';
import { cn } from '@/lib/utils';

const PAGE = 50;
const ALL = '__all__';
/** How long typing rests before the search goes to the service. */
const SETTLE_MS = 250;
/** Each kind of report keeps its series slot (src/lib/seriesColours.ts). */
const TYPE_SLOT: Record<string, number> = { research: 1, design: 7, analysis: 6, 'meeting-minutes': 2 };

type Texts = Translations['reports'];

function sizeOf(bytes: number, t: Texts): string {
  return bytes >= 1024 ? `${(bytes / 1024).toFixed(1)} ${t.kb}` : `${bytes} ${t.bytes}`;
}

function typeName(type: string, t: Texts): string {
  return t.types[type as keyof Texts['types']] ?? type;
}

/** What a person calls a report: the heading it opens with, else the topic it was saved under. */
function reportName(report: ReportMeta): string {
  return report.title || report.topic;
}

const DAY_MS = 86_400_000;

/** A day's heading in the list: today, yesterday (on this computer's calendar), else the date as stored. */
function dayHeading(date: string, t: Texts, now: Date): string {
  if (!date) return t.undated;
  const pad = (n: number) => String(n).padStart(2, '0');
  const today = calendarDate(`${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`);
  const daysAgo = (today.getTime() - calendarDate(date).getTime()) / DAY_MS;
  if (daysAgo === 0) return t.today;
  if (daysAgo === 1) return t.yesterday;
  return date;
}

/** The reports in view, newest first: what was listed and what the service found for the search, once each. */
function inView(listed: ReportMeta[], found: ReportMeta[] | undefined, query: string, author: string): ReportMeta[] {
  const needle = query.toLowerCase();
  const matches = (report: ReportMeta) => !needle
    || [report.title ?? '', report.topic, report.author].some((text) => text.toLowerCase().includes(needle));
  const seen = new Set<string>();
  const rows = [...listed.filter(matches), ...(needle ? found ?? [] : [])].filter((report) => {
    if (seen.has(report.id)) return false;
    seen.add(report.id);
    return author === ALL || report.author === author;
  });
  // The service lists by when each was saved; a found one older than the listed goes after them, by day.
  return rows.sort((a, b) => b.date.localeCompare(a.date));
}

function TypeTag({ type, t }: { type: string; t: Texts }) {
  const slot = TYPE_SLOT[type];
  return <span className={cn('d-tag', slot ? categoryTag(slot) : OTHER_TAG)}>{typeName(type, t)}</span>;
}

function ReportRow({ report, open, onOpen, t }: { report: ReportMeta; open: boolean; onOpen: () => void; t: Texts }) {
  return (
    <button type="button" className="d-row d-rep" data-report-row aria-pressed={open} onClick={onOpen}
      title={report.title ? report.topic : undefined}>
      <span className="d-what">
        <strong className="cut">{reportName(report)}</strong>
        <small className="cut">{report.author}</small>
      </span>
      {report.report_type && <TypeTag type={report.report_type} t={t} />}
    </button>
  );
}

/** Where the service's search for what is typed stands: not asked (nothing typed), asking, failed, or answered. */
type Remote = { state: 'none' | 'asking' | 'answered' } | { state: 'failed'; error: Error };

function ReportList({ rows, openId, onOpen, loading, error, remote, more, onMore, capped, t }: {
  rows: ReportMeta[];
  openId: string | null;
  onOpen: (id: string) => void;
  loading: boolean;
  error: Error | null;
  remote: Remote;
  more: boolean;
  onMore: () => void;
  capped: boolean;
  t: Texts;
}) {
  const today = useMemo(() => new Date(), []);
  const days: Array<[string, ReportMeta[]]> = [];
  for (const report of rows) {
    const last = days[days.length - 1];
    if (last && last[0] === report.date) last[1].push(report);
    else days.push([report.date, [report]]);
  }
  return (
    <nav className="d-panel d-replist" aria-label={t.title}>
      {loading && rows.length === 0 && <div className="d-rows">{[0, 1, 2, 3].map((n) => <Skeleton key={n} className="h-10 w-full" />)}</div>}
      {error && <p role="alert" className="d-trouble inline">{t.loadFailed(error.message)}</p>}
      {remote.state === 'failed' && <p role="alert" className="d-trouble inline">{t.searchFailed(remote.error.message)}</p>}
      {/* Nothing to show is said only once every read that could have found one has answered. */}
      {!loading && !error && remote.state !== 'asking' && remote.state !== 'failed' && rows.length === 0 && (
        <p className="d-none">{remote.state === 'none' ? t.noReports : t.noMatch}</p>
      )}
      {days.map(([date, reports]) => (
        <section key={date} className="d-block" aria-label={dayHeading(date, t, today)}>
          <h3>{dayHeading(date, t, today)}<span className="num"> {reports.length}</span></h3>
          <div className="d-rows">
            {reports.map((report) => (
              <ReportRow key={report.id} report={report} open={report.id === openId} onOpen={() => onOpen(report.id)} t={t} />
            ))}
          </div>
        </section>
      ))}
      {remote.state === 'asking' && <p role="status" className="d-none">{t.searchingOlder}</p>}
      {more && <button type="button" className="d-btn" onClick={onMore}>{t.earlier}</button>}
      {capped && <p className="d-none">{t.searchForOlder}</p>}
    </nav>
  );
}

function Reader({ id, onClose, t }: { id: string; onClose: () => void; t: Texts }) {
  const { data, isLoading, error } = useReportDetail(id);
  const back = (
    <button type="button" className="d-crumb" onClick={onClose}><ChevronLeft aria-hidden="true" />{t.backToList}</button>
  );
  if (isLoading) {
    return <article className="d-panel d-reader">{back}<Skeleton className="h-6 w-1/2" /><Skeleton className="h-4 w-full" /><Skeleton className="h-4 w-4/5" /></article>;
  }
  if (error || !data) {
    return <article className="d-panel d-reader">{back}<p role="alert" className="d-trouble inline">{t.loadFailed(error?.message ?? '')}</p></article>;
  }
  return (
    <article className="d-panel d-reader" aria-label={reportName(data)}>
      {back}
      <p className="d-meta num">
        <span>{data.author}</span>
        {data.report_type && <span><TypeTag type={data.report_type} t={t} /></span>}
        {data.date && <span>{data.date}</span>}
        <span>{sizeOf(data.size_bytes, t)}</span>
        {data.title && <span className="font-mono cut" title={data.topic}>{data.topic}</span>}
      </p>
      {/* A report that opens with its heading shows it once, as written. */}
      {!data.title && <h2 className="d-reader-title">{data.topic}</h2>}
      <div className="md-prose max-w-none">
        <ReactMarkdown remarkPlugins={[remarkGfm]}>{data.content}</ReactMarkdown>
      </div>
    </article>
  );
}

/**
 * /reports: the newest reports, by day, and the one opened beside them. The open report and the
 * project are in the address. Typing narrows what is listed at once; resting on it also asks the
 * service, so a report older than the list is found by its topic.
 */
export function ReportsPage() {
  const t = useT().reports;
  const phone = useMedia(PHONE);
  const [search, setSearch] = useSearchParams();
  const { data: projectsData } = useProjects();
  const projects = projectsData?.data ?? [];
  const project = search.get('project') ?? '';
  const openId = search.get('report');
  const [typed, setTyped] = useState('');
  const [query, setQuery] = useState('');
  const settle = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [author, setAuthor] = useState(ALL);
  const [shown, setShown] = useState(PAGE);

  // One more than is shown tells whether there are more.
  const listed = useReports({ projectId: project, limit: Math.min(shown + 1, REPORTS_MOST) });
  const found = useReports({ projectId: project, topic: query, limit: PAGE, enabled: query.length > 0 });
  const needle = typed.trim();
  // The service's answer counts only for what is typed now: while a new word settles, the last one's is not shown.
  const asked = needle !== '' && query === needle;
  let remote: Remote = { state: 'none' };
  if (needle && !asked) remote = { state: 'asking' };
  else if (asked && found.error) remote = { state: 'failed', error: found.error };
  else if (asked) remote = { state: found.isPending ? 'asking' : 'answered' };
  const listedRows = listed.data ?? [];
  const rows = inView(listedRows.slice(0, shown), asked ? found.data : undefined, needle, author);
  const authors = [...new Set(listedRows.map((report) => report.author))];
  const more = !needle && listedRows.length > shown;
  const capped = !needle && shown >= REPORTS_MOST && listedRows.length >= REPORTS_MOST;

  const type = (value: string) => {
    setTyped(value);
    if (settle.current) clearTimeout(settle.current);
    settle.current = setTimeout(() => setQuery(value.trim()), SETTLE_MS);
  };
  const open = (id: string | null) => setSearch(withParam('report', id ?? ''));
  const reading = openId !== null;

  return (
    <div className={cn('d-page d-reports', reading && 'reading')}>
      <form role="search" className="d-bar" onSubmit={(event) => { event.preventDefault(); setQuery(typed.trim()); }}>
        <label className="d-search">
          <Search aria-hidden="true" />
          <input type="search" value={typed} placeholder={t.searchPlaceholder} aria-label={t.searchPlaceholder}
            onChange={(event) => type(event.target.value)} />
        </label>
        <Select value={project || ALL} onValueChange={(value) => { setShown(PAGE); setSearch(withParam('project', value === ALL || !value ? '' : value), { replace: true }); }}>
          <SelectTrigger size="sm" aria-label={t.allProjects}><SelectValue>{(value: string) => (value === ALL ? t.allProjects : projects.find((p) => p.id === value)?.name ?? value)}</SelectValue></SelectTrigger>
          <SelectContent>
            <SelectItem value={ALL}>{t.allProjects}</SelectItem>
            {projects.map((p) => <SelectItem key={p.id} value={p.id}>{p.name}</SelectItem>)}
          </SelectContent>
        </Select>
        <Select value={author} onValueChange={(value) => setAuthor(value ?? ALL)}>
          <SelectTrigger size="sm" aria-label={t.filterAuthor}><SelectValue>{(value: string) => (value === ALL ? t.filterAuthor : value)}</SelectValue></SelectTrigger>
          <SelectContent>
            <SelectItem value={ALL}>{t.filterAuthor}</SelectItem>
            {authors.map((name) => <SelectItem key={name} value={name}>{name}</SelectItem>)}
          </SelectContent>
        </Select>
        <span className="d-meta num end">{t.count(rows.length)}</span>
      </form>
      <div className="d-read">
        {!(phone && reading) && (
          <ReportList rows={rows} openId={openId} onOpen={open} loading={listed.isLoading} error={listed.error}
            remote={remote} more={more} onMore={() => setShown((n) => Math.min(n + PAGE, REPORTS_MOST))} capped={capped} t={t} />
        )}
        {reading && <Reader id={openId} onClose={() => open(null)} t={t} />}
      </div>
    </div>
  );
}
