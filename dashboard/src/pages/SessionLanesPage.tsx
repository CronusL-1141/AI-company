import { useState } from 'react';
import { Link, useParams, useSearchParams } from 'react-router-dom';
import { ChevronLeft, ChevronRight, X } from 'lucide-react';
import { useSessionLanes } from '@/api/execution';
import type { LaneMembers, LaneWindowRequest } from '@/api/execution';
import { ApiHttpError } from '@/api/client';
import { Skeleton } from '@/components/ui/skeleton';
import { LaneDetailDrawer } from '@/components/execution/LaneDetailDrawer';
import { LaneLedgerTable } from '@/components/execution/LaneLedgerTable';
import { LaneStateBadge } from '@/components/execution/LaneStateBadge';
import { LaneTimeline } from '@/components/execution/LaneTimeline';
import { ShortSessionId } from '@/components/projects/SessionCard';
import { useT } from '@/i18n';
import { readableHarness } from '@/lib/agentPresentation';
import { formatDateTime, serverTimeMs } from '@/lib/datetime';
import { withParam } from '@/lib/searchParams';
import { shiftWindow, windowEndingAt } from '@/lib/laneGeometry';
import { cn } from '@/lib/utils';

const HOUR_MS = 3600 * 1000;
const SPANS: [number, 'span1h' | 'span6h' | 'span24h'][] = [[1, 'span1h'], [6, 'span6h'], [24, 'span24h']];
const RANGE = { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' } as const;

/** The window in the address: ?start=&end=, ?span=all, or nothing for the default six hours. */
function requestedWindow(params: URLSearchParams): LaneWindowRequest {
  if (params.get('span') === 'all') return { span: 'all' };
  const start = params.get('start');
  const end = params.get('end');
  return start && end ? { start, end } : null;
}

/** The members in the address: ?only=finished keeps the subagents that no longer work (a session's done count). */
function requestedMembers(params: URLSearchParams): LaneMembers {
  return params.get('only') === 'finished' ? 'finished' : 'all';
}

/**
 * /sessions/:id: who a session sent out, when each worked and how it stands, over a window of time
 * (the last six hours of activity unless the address names another); a lane opens its details.
 */
export function SessionLanesPage() {
  const t = useT();
  const e = t.execution;
  const { sessionId = '' } = useParams<{ sessionId: string }>();
  const [params, setParams] = useSearchParams();
  const [view, setView] = useState<'lanes' | 'ledger'>('lanes');
  const [selected, setSelected] = useState<string | null>(null);
  const requested = requestedWindow(params);
  const members = requestedMembers(params);
  const query = useSessionLanes(sessionId, requested, members);
  const pages = query.data?.pages ?? [];
  const first = pages[0];
  const lanes = pages.flatMap((page) => page.lanes);
  const nowMs = query.dataUpdatedAt || Date.now();
  const session = first?.sessions[0];
  const notFound = query.error instanceof ApiHttpError && query.error.status === 404;

  // Another window keeps the members asked for.
  const goTo = (next: LaneWindowRequest) => {
    const only: Record<string, string> = members === 'finished' ? { only: 'finished' } : {};
    if (next === null) setParams(only);
    else if ('span' in next) setParams({ span: 'all', ...only });
    else setParams({ start: next.start, end: next.end, ...only });
  };
  const everyone = () => setParams(withParam('only', ''));
  const windowEnd = first ? serverTimeMs(first.window.end) : nowMs;
  const all = !!requested && 'span' in requested;

  return (
    <div className="d-page d-session-lanes">
      <Link to={session?.project_id ? `/projects/${session.project_id}` : '/projects'} className="d-crumb">
        <ChevronLeft aria-hidden="true" />{e.backToProject}
      </Link>
      <header className="d-phead">
        <div className="d-ttl">
          <h2>{session?.title || session?.leader_name || e.pageTitle}</h2>
          <p className="d-meta num">
            {session?.state && <LaneStateBadge state={session.state} idleMs={session.idle_ms} />}
            {session && <span>{readableHarness(session.harness, e.harnessUnknown)}</span>}
            <span>{e.sessionLabel} <ShortSessionId id={sessionId} /></span>
            {first && <span>{e.footer(first.totals.lanes_total, first.totals.lanes_in_window)}</span>}
            {first && <span>{e.peak(first.totals.peak_concurrency)}</span>}
          </p>
        </div>
      </header>

      <div className="d-bar">
        <button type="button" className="d-btn" disabled={!first} onClick={() => first && goTo(shiftWindow(first.window, -1))}>
          <ChevronLeft aria-hidden="true" />{e.earlier}
        </button>
        <button type="button" className="d-btn" disabled={!first || windowEnd >= nowMs} onClick={() => first && goTo(shiftWindow(first.window, 1))}>
          {e.later}<ChevronRight aria-hidden="true" />
        </button>
        <div className="d-faces" role="group" aria-label={e.windowLabel}>
          {SPANS.map(([hours, key]) => (
            <button key={key} type="button" className="d-face" disabled={!first}
              onClick={() => goTo(windowEndingAt(Math.min(windowEnd, nowMs), hours * HOUR_MS))}>{e[key]}</button>
          ))}
          <button type="button" className={cn('d-face', all && 'on')} aria-pressed={all} onClick={() => goTo({ span: 'all' })}>{e.spanAll}</button>
          <button type="button" className={cn('d-face', requested === null && 'on')} aria-pressed={requested === null} onClick={() => goTo(null)}>{e.latest}</button>
        </div>
        {members === 'finished' && (
          <button type="button" className="d-chip" onClick={everyone} aria-label={e.everyMember}>
            {e.onlyFinished}<X aria-hidden="true" />
          </button>
        )}
        <div className="d-faces end" role="group" aria-label={e.viewLabel}>
          {(['lanes', 'ledger'] as const).map((key) => (
            <button key={key} type="button" className={cn('d-face', view === key && 'on')} aria-pressed={view === key} onClick={() => setView(key)}>
              {key === 'lanes' ? e.lanesView : e.ledgerView}
            </button>
          ))}
        </div>
      </div>
      {first && (
        <p className="d-meta num">
          <span>{formatDateTime(first.window.start, RANGE)} → {formatDateTime(first.window.end, RANGE)}</span>
          <span>{e.outputCoverage(first.totals.lanes_measured, first.totals.lanes_in_window)}</span>
        </p>
      )}
      {first && !first.complete && <p role="alert" className="d-note">{e.incomplete}</p>}

      <section className="d-panel" aria-label={e.pageTitle}>
        {query.isLoading && (
          <div className="d-rows" role="status" aria-label={e.loading}>
            <Skeleton className="h-8 w-full" /><Skeleton className="h-8 w-full" /><Skeleton className="h-8 w-full" />
          </div>
        )}
        {query.error && <p role="alert" className="d-none">{notFound ? e.notFound : e.loadFailed}</p>}
        {first && lanes.length === 0 && <p className="d-none">{e.emptyWindow}</p>}
        {first && lanes.length > 0 && (view === 'lanes'
          ? <LaneTimeline lanes={lanes} window={first.window} workflowRuns={first.workflow_runs} nowMs={nowMs} onSelect={setSelected} />
          : <LaneLedgerTable lanes={lanes} onSelect={setSelected} />)}
        {query.hasNextPage && (
          <button type="button" className="d-btn" disabled={query.isFetchingNextPage} onClick={() => void query.fetchNextPage()}>
            {e.loadMore}
          </button>
        )}
      </section>

      <LaneDetailDrawer agentId={selected} onClose={() => setSelected(null)} />
    </div>
  );
}
