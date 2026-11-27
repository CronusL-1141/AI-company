import type { ReactNode } from 'react';
import { useLaneDetail } from '@/api/execution';
import type { LaneDetail, LaneNote } from '@/api/execution';
import { useAgentActivities } from '@/api/activities';
import { Badge } from '@/components/ui/badge';
import { Sheet, SheetContent, SheetHeader, SheetTitle } from '@/components/ui/sheet';
import { Skeleton } from '@/components/ui/skeleton';
import { StatusIcon } from '@/components/agents/ActivityLog';
import { ContextWatermarkBar } from '@/components/shared/ContextWatermarkBar';
import { unattributedReasonLabel } from '@/components/usage/unattributedReasons';
import { useT } from '@/i18n';
import type { Translations } from '@/i18n';
import { formatDateTime, formatTime } from '@/lib/datetime';
import { LaneStateBadge } from './LaneStateBadge';
import { formatTokenCount } from './laneFormat';

const RECENT_TOOLS = 20;

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="space-y-1.5 border-t pt-3">
      <h3 className="text-xs font-semibold text-muted-foreground">{title}</h3>
      {children}
    </section>
  );
}

function Note({ note, empty }: { note: LaneNote | null; empty: string }) {
  const t = useT();
  if (!note) return <p className="text-xs text-muted-foreground">{empty}</p>;
  return (
    <div className="space-y-1 text-xs">
      <p className="text-muted-foreground tabular-nums">
        {formatDateTime(note.at)}
        {note.caller_name && note.kind !== 'handback' ? ` · ${t.execution.dispatchedBy(note.caller_name)}` : ''}
        {note.paired_by_time ? ` · ${t.execution.pairedByTime}` : ''}
      </p>
      {note.body_head && (
        <pre className="max-h-48 overflow-auto whitespace-pre-wrap rounded bg-muted/40 p-2 font-sans text-xs">{note.body_head}</pre>
      )}
    </div>
  );
}

function Usage({ detail, t }: { detail: LaneDetail; t: Translations }) {
  const usage = detail.usage;
  const measured = usage.measured_at !== null;
  const value = (n: number | null) => (measured && n !== null ? formatTokenCount(n) : t.execution.notMeasured);
  const layers: [string, number | null][] = [
    [t.execution.layerOutput, usage.output_tokens],
    [t.execution.layerInput, usage.input_tokens],
    [t.execution.layerCacheCreation, usage.cache_creation_tokens],
    [t.execution.layerCacheRead, usage.cache_read_tokens],
  ];
  return (
    <div className="space-y-2 text-xs">
      <div className="flex items-center gap-2">
        <span className="text-muted-foreground">{t.execution.usageMetric}</span>
        <Badge variant="outline" className="font-mono text-[10px]">{usage.tokens_metric}</Badge>
      </div>
      <dl className="grid grid-cols-[8rem_1fr] gap-y-0.5 tabular-nums">
        {layers.map(([label, n]) => (
          <div key={label} className="contents">
            <dt className="text-muted-foreground">{label}</dt><dd>{value(n)}</dd>
          </div>
        ))}
        {usage.reasoning_output_tokens !== null && (
          <div className="contents">
            <dt className="pl-3 text-muted-foreground">{t.execution.layerReasoning}</dt>
            <dd>{value(usage.reasoning_output_tokens)}</dd>
          </div>
        )}
      </dl>
      {measured && <p className="text-muted-foreground">{t.execution.measuredAt}: {formatDateTime(usage.measured_at)}</p>}
      {usage.unmeasurable && (
        <p className="text-amber-700 dark:text-amber-300" title={unattributedReasonLabel(t, usage.unmeasurable)?.hint}>
          {t.execution.unattributedReason(unattributedReasonLabel(t, usage.unmeasurable)?.name ?? usage.unmeasurable)}
        </p>
      )}
      {usage.ctx_pct !== null && (
        <div>
          <p className="text-muted-foreground">{t.execution.contextWatermark}</p>
          <ContextWatermarkBar pct={usage.ctx_pct} tokens={usage.ctx_tokens} className="mt-1 max-w-xs" />
        </div>
      )}
    </div>
  );
}

function RecentTools({ agentId }: { agentId: string }) {
  const t = useT();
  const { data } = useAgentActivities(agentId, RECENT_TOOLS);
  const rows = data?.data ?? [];
  if (rows.length === 0) return <p className="text-xs text-muted-foreground">{t.execution.noTools}</p>;
  return (
    <ul className="space-y-0.5 text-xs">
      {rows.map((row) => (
        <li key={row.id} className="flex items-center gap-2 min-w-0">
          <span className="shrink-0 tabular-nums text-muted-foreground">{formatTime(row.timestamp, { hour12: false })}</span>
          <StatusIcon status={row.status} />
          <span className="shrink-0 font-mono">{row.tool_name}</span>
          <span className="truncate text-muted-foreground" title={row.input_summary}>{row.input_summary}</span>
        </li>
      ))}
    </ul>
  );
}

export function LaneDetailDrawer({ agentId, onClose }: { agentId: string | null; onClose: () => void }) {
  const t = useT();
  const { data: detail, isLoading } = useLaneDetail(agentId);
  return (
    <Sheet open={!!agentId} onOpenChange={(open) => { if (!open) onClose(); }}>
      <SheetContent side="right" className="w-full overflow-y-auto sm:max-w-lg">
        <SheetHeader>
          <SheetTitle>{detail?.lane.title ?? t.execution.drawerTitle}</SheetTitle>
          {detail && (
            <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
              <LaneStateBadge state={detail.lane.state} idleMs={detail.lane.idle_ms} />
              <span>{[detail.lane.agent_type || detail.lane.agent_name, detail.lane.model].filter(Boolean).join(' · ')}</span>
            </div>
          )}
        </SheetHeader>
        <div className="space-y-3 px-4 pb-6">
          {isLoading || !detail ? (
            <Skeleton className="h-40 w-full" />
          ) : (
            <>
              {!detail.complete && <p role="alert" className="text-xs text-amber-700">{t.execution.incomplete}</p>}
              <Section title={t.execution.sectionDispatch}>
                <Note note={detail.dispatch} empty={t.execution.noDispatch} />
                {detail.lane.task_ids.length > 0 && (
                  <p className="text-xs">{t.execution.tasks}: {detail.lane.task_ids.map((id) => (
                    <span key={id} className="mr-2 font-mono" title={id}>{id.slice(0, 8)}</span>
                  ))}</p>
                )}
                {detail.segments.length > 0 && (
                  <div className="text-xs">
                    <p className="text-muted-foreground">{t.execution.segments}</p>
                    <ul className="tabular-nums">
                      {detail.segments.map((segment) => (
                        <li key={segment.start}>
                          {segment.opened_by === 'wake' ? t.execution.openedByWake : t.execution.openedByDispatch}
                          {' '}{formatDateTime(segment.start)} → {segment.end ? formatDateTime(segment.end) : t.execution.segmentOpen}
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
              </Section>
              <Section title={t.execution.sectionHandback}>
                <Note note={detail.handback} empty={t.execution.noHandback} />
                {(detail.memo_calls > 0 || detail.report_calls > 0) && (
                  <p className="text-xs text-muted-foreground">
                    {t.execution.memoCalls(detail.memo_calls)} · {t.execution.reportCalls(detail.report_calls)}
                  </p>
                )}
              </Section>
              <Section title={t.execution.sectionUsage}>
                <Usage detail={detail} t={t} />
              </Section>
              <Section title={t.execution.sectionTools}>
                {agentId && <RecentTools agentId={agentId} />}
              </Section>
            </>
          )}
        </div>
      </SheetContent>
    </Sheet>
  );
}
