import { useState } from 'react';
import { Link, useParams, useSearchParams } from 'react-router-dom';
import { ArrowLeft, ChevronLeft, ChevronRight } from 'lucide-react';
import { useSessionLanes } from '@/api/execution';
import type { LaneWindowRequest } from '@/api/execution';
import { ApiHttpError } from '@/api/client';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Skeleton } from '@/components/ui/skeleton';
import { LaneDetailDrawer } from '@/components/execution/LaneDetailDrawer';
import { LaneLedgerTable } from '@/components/execution/LaneLedgerTable';
import { LaneStateBadge } from '@/components/execution/LaneStateBadge';
import { LaneTimeline } from '@/components/execution/LaneTimeline';
import { useT } from '@/i18n';
import { formatDateTime, serverTimeMs } from '@/lib/datetime';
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

export function SessionLanesPage() {
  const t = useT();
  const { sessionId = '' } = useParams<{ sessionId: string }>();
  const [params, setParams] = useSearchParams();
  const [view, setView] = useState<'lanes' | 'ledger'>('lanes');
  const [selected, setSelected] = useState<string | null>(null);
  const requested = requestedWindow(params);
  const query = useSessionLanes(sessionId, requested);
  const pages = query.data?.pages ?? [];
  const first = pages[0];
  const lanes = pages.flatMap((page) => page.lanes);
  const nowMs = query.dataUpdatedAt || Date.now();
  const session = first?.sessions[0];
  const notFound = query.error instanceof ApiHttpError && query.error.status === 404;

  const goTo = (next: LaneWindowRequest) => {
    if (next === null) setParams({});
    else if ('span' in next) setParams({ span: 'all' });
    else setParams({ start: next.start, end: next.end });
  };
  const windowEnd = first ? serverTimeMs(first.window.end) : nowMs;

  return (
    <div className="space-y-4">
      <Button variant="ghost" className="-ml-2" render={<Link to={session?.project_id ? `/projects/${session.project_id}` : '/projects'} />}>
        <ArrowLeft className="mr-2 h-4 w-4" /> {t.execution.backToProject}
      </Button>

      <Card>
        <CardHeader className="pb-3">
          <div className="flex flex-wrap items-center gap-3">
            <CardTitle className="text-base">{t.execution.pageTitle}</CardTitle>
            {session && (
              <>
                <span className="text-sm font-medium">{session.leader_name}</span>
                {session.state && <LaneStateBadge state={session.state} idleMs={session.idle_ms} />}
                <span className="text-xs text-muted-foreground">{session.harness ?? ''}</span>
              </>
            )}
            <span className="font-mono text-xs text-muted-foreground break-all">{t.execution.sessionLabel} {sessionId}</span>
          </div>
        </CardHeader>
        <CardContent className="space-y-3">
          <div className="flex flex-wrap items-center gap-2">
            <Button size="sm" variant="outline" disabled={!first} onClick={() => first && goTo(shiftWindow(first.window, -1))}>
              <ChevronLeft className="mr-1 h-3 w-3" />{t.execution.earlier}
            </Button>
            <Button size="sm" variant="outline" disabled={!first || windowEnd >= nowMs}
              onClick={() => first && goTo(shiftWindow(first.window, 1))}>
              {t.execution.later}<ChevronRight className="ml-1 h-3 w-3" />
            </Button>
            {SPANS.map(([hours, key]) => (
              <Button key={key} size="sm" variant="outline" disabled={!first}
                onClick={() => goTo(windowEndingAt(Math.min(windowEnd, nowMs), hours * HOUR_MS))}>
                {t.execution[key]}
              </Button>
            ))}
            <Button size="sm" variant={requested && 'span' in requested ? 'default' : 'outline'} onClick={() => goTo({ span: 'all' })}>
              {t.execution.spanAll}
            </Button>
            <Button size="sm" variant={requested === null ? 'default' : 'outline'} onClick={() => goTo(null)}>
              {t.execution.latest}
            </Button>
            <div className="ml-auto flex gap-1">
              {(['lanes', 'ledger'] as const).map((key) => (
                <Button key={key} size="sm" variant={view === key ? 'default' : 'outline'} onClick={() => setView(key)}>
                  {key === 'lanes' ? t.execution.lanesView : t.execution.ledgerView}
                </Button>
              ))}
            </div>
          </div>

          {first && (
            <p className="text-xs text-muted-foreground tabular-nums">
              {formatDateTime(first.window.start, RANGE)} → {formatDateTime(first.window.end, RANGE)}
              {' · '}{t.execution.footer(first.totals.lanes_total, first.totals.lanes_in_window)}
              {' · '}{t.execution.peak(first.totals.peak_concurrency)}
              {' · '}{t.execution.outputCoverage(first.totals.lanes_measured, first.totals.lanes_in_window)}
            </p>
          )}
          {first && !first.complete && <p role="alert" className="text-xs text-warning-ink">{t.execution.incomplete}</p>}

          {query.isLoading ? (
            <div className="space-y-2" role="status" aria-label={t.execution.loading}>
              <Skeleton className="h-8 w-full" /><Skeleton className="h-8 w-full" /><Skeleton className="h-8 w-full" />
            </div>
          ) : query.error ? (
            <p role="alert" className="text-sm text-muted-foreground">{notFound ? t.execution.notFound : t.execution.loadFailed}</p>
          ) : first && lanes.length === 0 ? (
            <p className="py-6 text-center text-sm text-muted-foreground">{t.execution.emptyWindow}</p>
          ) : first && view === 'lanes' ? (
            <LaneTimeline lanes={lanes} window={first.window} workflowRuns={first.workflow_runs} nowMs={nowMs}
              onSelect={setSelected} />
          ) : first ? (
            <LaneLedgerTable lanes={lanes} onSelect={setSelected} />
          ) : null}

          {query.hasNextPage && (
            <Button size="sm" variant="outline" className={cn('w-full')} disabled={query.isFetchingNextPage}
              onClick={() => void query.fetchNextPage()}>
              {t.execution.loadMore}
            </Button>
          )}
        </CardContent>
      </Card>

      <LaneDetailDrawer agentId={selected} onClose={() => setSelected(null)} />
    </div>
  );
}
