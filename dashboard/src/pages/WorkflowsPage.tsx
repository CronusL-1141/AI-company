import { useMemo, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { ArrowUpDown, ChevronLeft, RefreshCw } from 'lucide-react';
import { Skeleton } from '@/components/ui/skeleton';
import { LoadingRows } from '@/components/desk/LoadingRows';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { FoldBox } from '@/components/desk/Fold';
import { ProjectFilter } from '@/components/desk/ProjectFilter';
import { useAddressParam } from '@/hooks/useAddressParam';
import { MetricBadge } from '@/components/shared/MetricBadge';
import { useToast } from '@/components/shared/useToast';
import { NodeBadge } from '@/components/sync/NodeBadge';
import { AgentStateBadge } from '@/components/workflows/AgentStateBadge';
import { fmtDuration, isLiveStatus, RunStatusBadge, runStatusLabel } from '@/components/workflows/RunStatus';
import {
  useReconcileWorkflows, useWorkflow, useWorkflowAgents, useWorkflows,
  type ReconcileResult, type WorkflowAgent, type WorkflowRun, type WorkflowStatus,
} from '@/api/workflows';
import { originParam } from '@/lib/nodes';
import { useNodeFilter } from '@/stores/nodeFilter';
import { useT, type Translations } from '@/i18n';
import { formatDateTimeSystemLocale, serverTimeMs } from '@/lib/datetime';
import { cn } from '@/lib/utils';

type Texts = Translations['workflows'];
const ALL = '__all__';
const STATUSES: WorkflowStatus[] = ['planned', 'running', 'completed', 'interrupted', 'killed', 'failed'];
const PAGE = 50;
/** The service lists at most this many (GET /api/workflows, limit le=200). */
const MOST = 200;

function fmtTokens(n: number | null | undefined): string {
  const v = n ?? 0;
  if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(1)}M`;
  if (v >= 1_000) return `${(v / 1_000).toFixed(1)}K`;
  return String(v);
}

function toMs(s: string | null | undefined): number | null {
  if (!s) return null;
  const v = serverTimeMs(s);
  return Number.isFinite(v) ? v : null;
}

/**
 * A run's context figure: the live estimate (≈) while it runs, the final one after. It is a last-turn
 * context reading, not consumption (aiteam.types names the metrics): badged where nothing else names it.
 */
function RunContext({ run, t, badged = false }: { run: WorkflowRun; t: Texts; badged?: boolean }) {
  return (
    <span className="d-wf-ctx">
      {isLiveStatus(run.status) ? <span title={t.liveApprox}>≈{fmtTokens(run.live_tokens)}</span> : fmtTokens(run.total_tokens)}
      {badged && <MetricBadge metric="ctx_last" compact />}
    </span>
  );
}

/**
 * The planned agent count as it can be known (task cc62ba76). It is a static lower bound: the
 * hook counts the literal agent calls of the script, and a fan-out over runtime data adds more,
 * so "8 actual / plan 2" is normal. With fan-outs it reads "plan ≥N"; with no parse at all (runs
 * filled in from their files) "plan unknown", never "/0". Never raised to the actual, never drawn
 * as a share of it.
 */
function plannedPresentation(t: Texts, run: WorkflowRun): { text: string; title: string } {
  const planned = run.planned_agent_count ?? 0;
  const dynamic = run.dynamic_nodes ?? 0;
  if (planned <= 0) return { text: t.plannedUnknown, title: t.plannedUnknownHint };
  if (dynamic > 0) return { text: `${t.plannedPrefix} ≥${planned}`, title: t.plannedDynamicHint(dynamic) };
  return { text: `${t.plannedPrefix} ${planned}`, title: t.plannedStaticHint };
}

/** Where a run's record came from, in words; a source newer than this page as written. */
function sourceName(t: Texts, source: string): string {
  return t.sources[source as keyof Texts['sources']] ?? source;
}

/**
 * What a sync did, as the service counted it: it answers 200 with the files it could not read
 * counted apart, and those are said, not taken for "no change".
 */
function syncOutcome(t: Texts, result: ReconcileResult): string {
  if (result.errors > 0) {
    return result.ingested + result.updated > 0
      ? t.syncedWithErrors(result.ingested, result.updated, result.errors)
      : t.syncReadNothing(result.errors);
  }
  return result.scanned > 0 ? t.synced(result.ingested, result.updated) : t.noRunFiles;
}

function phaseLine(run: WorkflowRun): string {
  return (run.phases ?? []).map((phase) => phase.title).join(' › ');
}

// ─── the list ───────────────────────────────────────────────────────────────

/** One run as a row: its name and phases, its figures, its status; it opens the run. */
function WorkflowRow({ run, t }: { run: WorkflowRun; t: Texts }) {
  const plan = plannedPresentation(t, run);
  return (
    <Link to={`/workflows/${encodeURIComponent(run.wf_id)}`} className="d-row d-wf" data-workflow-row
      title={[run.wf_id, run.source && `${t.source}: ${sourceName(t, run.source)}`].filter(Boolean).join('\n')}>
      <span className="d-what">
        <strong className="cut">{run.name || run.wf_id}</strong>
        {phaseLine(run) && <small className="cut">{phaseLine(run)}</small>}
        <small className="d-meta num">
          <span title={plan.title}>{t.agentsCount(run.agent_count)} · {plan.text}</span>
          <RunContext run={run} t={t} badged />
          <span>{t.toolCalls(run.total_tool_calls)}</span>
          <span>{fmtDuration(run.duration_ms)}</span>
          {run.completed_at && <span>{t.completedAt} {formatDateTimeSystemLocale(run.completed_at)}</span>}
        </small>
      </span>
      <NodeBadge origin={run.origin_node} />
      <RunStatusBadge status={run.status} />
    </Link>
  );
}

/**
 * /workflows: the workflow runs, the live ones first, then the latest; a row opens a run. The
 * project and the status are in the address. Syncing reads the runs' files again and says what
 * it found.
 */
export function WorkflowsPage() {
  const t = useT();
  const w = t.workflows;
  const [project, setProject] = useAddressParam('project');
  const [status, setStatus] = useAddressParam('status');
  const [limit, setLimit] = useState(PAGE);
  const node = useNodeFilter((state) => state.node);
  const filters = useMemo(() => ({
    status: status || undefined, project_id: project || undefined, limit: limit === PAGE ? undefined : limit, ...originParam(node),
  }), [status, project, limit, node]);
  const { data, isLoading, error } = useWorkflows(filters);
  const runs = data ?? [];
  const live = runs.filter((run) => isLiveStatus(run.status));
  const rest = runs.filter((run) => !isLiveStatus(run.status));
  const reconcile = useReconcileWorkflows();
  const { showToast, toastNode } = useToast();

  const sync = () => reconcile.mutate(undefined, {
    onSuccess: (result) => showToast(syncOutcome(w, result)),
    onError: (failure) => showToast(w.syncFailed(failure.message)),
  });

  return (
    <div className="d-page d-workflows">
      {toastNode}
      <div className="d-bar">
        <ProjectFilter value={project} onChange={setProject} />
        <Select value={status || ALL} onValueChange={(next) => setStatus(!next || next === ALL ? '' : next)}>
          <SelectTrigger size="sm" aria-label={w.allStatus}>
            <SelectValue>{(shown: string) => (shown === ALL ? w.allStatus : runStatusLabel(t, shown))}</SelectValue>
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={ALL}>{w.allStatus}</SelectItem>
            {STATUSES.map((key) => <SelectItem key={key} value={key}>{runStatusLabel(t, key)}</SelectItem>)}
          </SelectContent>
        </Select>
        <button type="button" className="d-btn end" onClick={sync} disabled={reconcile.isPending} title={w.reconcileHint}>
          <RefreshCw aria-hidden="true" className={cn(reconcile.isPending && 'animate-spin')} />
          {reconcile.isPending ? w.reconciling : w.reconcile}
        </button>
      </div>

      {isLoading && <div className="d-panel"><LoadingRows height="h-14" /></div>}
      {error && <p role="alert" className="d-trouble inline">{w.loadFailed(error.message)}</p>}
      {!isLoading && !error && runs.length === 0 && <p className="d-none">{w.noWorkflows}</p>}
      {live.length > 0 && (
        <section className="d-panel d-block" aria-label={w.liveSection}>
          <h3>{w.liveSection}<span className="num"> {live.length}</span></h3>
          <div className="d-rows">{live.map((run) => <WorkflowRow key={run.wf_id} run={run} t={w} />)}</div>
        </section>
      )}
      {rest.length > 0 && (
        <section className="d-panel d-block" aria-label={w.recentSection}>
          <h3>{w.recentSection}<span className="num"> {rest.length}</span></h3>
          <div className="d-rows">{rest.map((run) => <WorkflowRow key={run.wf_id} run={run} t={w} />)}</div>
        </section>
      )}
      {/* A full answer may have more behind it, whichever group its runs fall in. */}
      {runs.length >= limit && limit < MOST && (
        <button type="button" className="d-btn" onClick={() => setLimit((n) => Math.min(n + PAGE, MOST))}>{w.earlier}</button>
      )}
    </div>
  );
}

// ─── a run ──────────────────────────────────────────────────────────────────

type SortKey = 'label' | 'model' | 'tokens' | 'tool_calls' | 'duration_ms' | 'state';

const SORT_VALUE: Record<SortKey, (agent: WorkflowAgent) => number | string> = {
  label: (agent) => agent.label ?? '',
  model: (agent) => agent.model ?? '',
  tokens: (agent) => agent.tokens ?? 0,
  tool_calls: (agent) => agent.tool_calls ?? 0,
  duration_ms: (agent) => agent.duration_ms ?? 0,
  state: (agent) => agent.state ?? '',
};

// A module-level component (react-hooks/static-components): not defined inside AgentTable.
function SortHead({ label, k, className, sortKey, onSort }: {
  label: React.ReactNode; k: SortKey; className?: string; sortKey: SortKey; onSort: (k: SortKey) => void;
}) {
  return (
    <TableHead className={className}>
      <button type="button" onClick={() => onSort(k)}
        className={cn('inline-flex items-center gap-1 hover:text-foreground', sortKey === k && 'font-medium text-foreground')}>
        {label}
        <ArrowUpDown className="h-3 w-3 opacity-60" />
      </button>
    </TableHead>
  );
}

/** An agent's name: its label, else (a label comes late, with the run's final file) its prompt's start. */
function agentName(agent: WorkflowAgent, cut: number): string {
  return agent.label || (agent.prompt_preview ? agent.prompt_preview.slice(0, cut) : '') || agent.cc_agent_id.slice(0, 8);
}

function AgentTable({ agents, t }: { agents: WorkflowAgent[]; t: Texts }) {
  const [sortKey, setSortKey] = useState<SortKey>('tokens');
  const [sortDir, setSortDir] = useState<'asc' | 'desc'>('desc');
  const sorted = useMemo(() => {
    const value = SORT_VALUE[sortKey];
    const ordered = [...agents].sort((a, b) => {
      const [x, y] = [value(a), value(b)];
      return typeof x === 'number' && typeof y === 'number' ? x - y : String(x).localeCompare(String(y));
    });
    return sortDir === 'asc' ? ordered : ordered.reverse();
  }, [agents, sortKey, sortDir]);

  function toggleSort(key: SortKey) {
    if (key === sortKey) setSortDir((d) => (d === 'asc' ? 'desc' : 'asc'));
    else {
      setSortKey(key);
      setSortDir('desc');
    }
  }

  if (agents.length === 0) return <p className="d-none">{t.noAgents}</p>;
  return (
    <div className="overflow-x-auto">
      <Table>
        <TableHeader>
          <TableRow>
            <SortHead label={t.colLabel} k="label" sortKey={sortKey} onSort={toggleSort} />
            <SortHead label={t.colModel} k="model" sortKey={sortKey} onSort={toggleSort} />
            <SortHead label={<span className="inline-flex items-center gap-1">{t.colTokens}<MetricBadge metric="ctx_last" compact /></span>}
              k="tokens" className="text-right" sortKey={sortKey} onSort={toggleSort} />
            <SortHead label={t.colToolCalls} k="tool_calls" className="text-right" sortKey={sortKey} onSort={toggleSort} />
            <SortHead label={t.colDuration} k="duration_ms" className="text-right" sortKey={sortKey} onSort={toggleSort} />
            <SortHead label={t.colState} k="state" sortKey={sortKey} onSort={toggleSort} />
            <TableHead>{t.colLastTool}</TableHead>
            <TableHead>{t.colResult}</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {sorted.map((a) => (
            <TableRow key={a.id || a.cc_agent_id}>
              <TableCell className={cn('max-w-[260px] truncate', a.label ? 'font-medium' : 'text-muted-foreground')} title={a.prompt_preview ?? a.cc_agent_id}>
                {agentName(a, 60)}
              </TableCell>
              <TableCell className="text-xs text-muted-foreground">{a.model ?? '—'}</TableCell>
              <TableCell className="text-right tabular-nums">{fmtTokens(a.tokens)}</TableCell>
              <TableCell className="text-right tabular-nums">{a.tool_calls ?? 0}</TableCell>
              <TableCell className="text-right tabular-nums">{fmtDuration(a.duration_ms)}</TableCell>
              <TableCell><AgentStateBadge state={a.state} /></TableCell>
              <TableCell className="text-xs text-muted-foreground" title={a.last_tool_summary ?? undefined}>{a.last_tool_name ?? '—'}</TableCell>
              <TableCell className="max-w-[280px] truncate text-xs text-muted-foreground" title={a.result_preview ?? ''}>{a.result_preview ?? '—'}</TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </div>
  );
}

// Phase swim lane: plain boxes, no chart library (design §10.8). The axis starts at the earliest
// start; it ends at completed_at for a finished run (else the latest start plus duration), at the
// latest activity for a live one. Bars move with the 15 s polling and the workflow events, no local
// ticker.

/** A bar's colour, as its state reads: done, failed, running, else quiet. */
function agentBarClass(state: string): string {
  if (state === 'done') return 'bg-success';
  if (state === 'error' || state === 'failed') return 'bg-destructive';
  if (state === 'running' || state === 'progress') return 'bg-info animate-pulse';
  return 'bg-muted-foreground/40';
}

interface SwimLaneRow {
  agent: WorkflowAgent;
  leftPct: number;
  widthPct: number;
  durationMs: number | null;
}

function axisEnd(run: WorkflowRun, agents: WorkflowAgent[], t0: number, live: boolean): number {
  if (live) {
    const acts = [toMs(run.last_activity_at), ...agents.map((a) => toMs(a.last_activity_at))].filter((v): v is number => v != null);
    return acts.length > 0 ? Math.max(...acts) : Date.now();
  }
  const completed = toMs(run.completed_at);
  if (completed != null) return completed;
  const ends = agents.map((a) => {
    const s = toMs(a.started_at);
    return s == null ? null : s + (a.duration_ms ?? 0);
  }).filter((v): v is number => v != null);
  return ends.length > 0 ? Math.max(...ends) : t0;
}

export function PhaseSwimLane({ run, agents }: { run: WorkflowRun; agents: WorkflowAgent[] }) {
  const t = useT().workflows;
  const live = isLiveStatus(run.status);

  const model = useMemo(() => {
    if (agents.length === 0) return null;
    const starts = [toMs(run.started_at), ...agents.map((a) => toMs(a.started_at))].filter((v): v is number => v != null);
    const t0 = starts.length > 0 ? Math.min(...starts) : (toMs(run.created_at) ?? Date.now());
    const t1 = axisEnd(run, agents, t0, live);
    const span = Math.max(t1 - t0, 1); // a single instant draws a full-width bar, never divides by zero

    const rows: SwimLaneRow[] = agents.map((a) => {
      const start = toMs(a.started_at) ?? toMs(a.queued_at) ?? t0;
      // A live bar ends at its latest activity (it moves with the polling).
      const end = a.state === 'running' || a.state === 'progress' ? toMs(a.last_activity_at) ?? t1
        : a.duration_ms != null ? start + a.duration_ms : toMs(a.last_activity_at) ?? start;
      const s = Math.min(Math.max(start, t0), t1);
      const e = Math.min(Math.max(end, s), t1);
      return { agent: a, leftPct: ((s - t0) / span) * 100, widthPct: Math.max(((e - s) / span) * 100, 0.75), durationMs: a.duration_ms ?? (e > s ? e - s : null) };
    });

    // By phase: numbered phases in order, then those without one ("phase pending").
    const byPhase = new Map<number, SwimLaneRow[]>();
    for (const r of rows) byPhase.set(r.agent.phase_index ?? 0, [...(byPhase.get(r.agent.phase_index ?? 0) ?? []), r]);
    const title = (idx: number, groupRows: SwimLaneRow[]) => (idx === 0 ? t.phasePending
      : groupRows.find((r) => r.agent.phase_title)?.agent.phase_title || (run.phases ?? []).find((p) => p.index === idx)?.title || t.phaseN(idx));
    const groups = [...byPhase.entries()]
      .sort(([a], [b]) => (a === 0 ? 1 : b === 0 ? -1 : a - b))
      .map(([idx, groupRows]) => ({
        phaseIndex: idx,
        title: title(idx, groupRows),
        rows: groupRows.sort((x, y) => (toMs(x.agent.started_at) ?? Number.MAX_SAFE_INTEGER) - (toMs(y.agent.started_at) ?? Number.MAX_SAFE_INTEGER)),
      }));
    return { groups, span };
  }, [run, agents, live, t]);

  if (!model) return <p className="d-none">{t.noAgents}</p>;
  return (
    <div className="d-lanes">
      {model.groups.map((g) => (
        <div key={g.phaseIndex} className="d-lanes-phase">
          <p className={cn('d-sub-head', g.phaseIndex === 0 && 'italic')}>{g.title}</p>
          {g.rows.map((r) => {
            const label = agentName(r.agent, 40);
            return (
              <div key={r.agent.id || r.agent.cc_agent_id} className="d-lane">
                <span className="cut" title={label}>{label}</span>
                <div className="d-lane-track">
                  <div data-swimlane-bar className={agentBarClass(r.agent.state)}
                    style={{ left: `${r.leftPct}%`, width: `${r.widthPct}%`, minWidth: '0.75%' }}
                    title={`${label} · ${fmtTokens(r.agent.tokens)} · ${fmtDuration(r.durationMs)}`} />
                </div>
              </div>
            );
          })}
        </div>
      ))}
      <div className="d-lane axis">
        <span />
        <div className="d-lane-ticks num">
          {[0, 0.25, 0.5, 0.75, 1].map((f) => <span key={f}>{fmtDuration(Math.round(model.span * f))}</span>)}
        </div>
      </div>
    </div>
  );
}

function resultText(result: unknown): string {
  if (result == null) return '';
  return typeof result === 'string' ? result : JSON.stringify(result, null, 2);
}

/**
 * /workflows/:id: how a run went (its figures and its summary), then each agent: on the phase lanes
 * and in a table. Its result, script and times are folded.
 */
export function WorkflowDetailPage() {
  const t = useT().workflows;
  const { wfId = '' } = useParams<{ wfId: string }>();
  const { data: run, isLoading, error } = useWorkflow(wfId);
  // A live run's agents are polled every 15 s, so its lanes move as it goes.
  const { data: agentsData, error: agentsError } = useWorkflowAgents(wfId, !!run && isLiveStatus(run.status));
  const agents = agentsData ?? [];

  const back = <Link to="/workflows" className="d-crumb"><ChevronLeft aria-hidden="true" />{t.backToList}</Link>;
  if (isLoading) {
    return <div className="d-page">{back}<Skeleton className="h-8 w-64" /><Skeleton className="h-24 w-full" /></div>;
  }
  if (error || agentsError || !run) {
    const failure = error ?? agentsError;
    return <div className="d-page">{back}<p role="alert" className="d-trouble inline">{failure ? t.loadFailed(failure.message) : t.notFound}</p></div>;
  }

  const plan = plannedPresentation(t, run);
  const result = resultText(run.result);
  return (
    <div className="d-page d-workflow">
      {back}
      <header className="d-phead">
        <div className="d-ttl">
          <h2>{run.name || run.wf_id}</h2>
          <p className="d-meta num">
            <RunStatusBadge status={run.status} />
            <NodeBadge origin={run.origin_node} />
            {run.started_at && <span>{t.startedAt} {formatDateTimeSystemLocale(run.started_at)}</span>}
            {run.completed_at && <span>{t.completedAt} {formatDateTimeSystemLocale(run.completed_at)}</span>}
            {run.project_id && <Link className="to" to={`/projects/${run.project_id}`}>{t.openProject}</Link>}
          </p>
        </div>
      </header>
      <div className="d-state d-figs">
        <dl>
          {/* The badge is the figure's label: it names the metric (a last-turn context, not consumption). */}
          <div><dd className="num"><RunContext run={run} t={t} /></dd><dt><MetricBadge metric="ctx_last" /></dt></div>
          <div><dd className="num">{run.total_tool_calls}</dd><dt>{t.totalToolCalls}</dt></div>
          <div><dd className="num">{fmtDuration(run.duration_ms)}</dd><dt>{t.duration}</dt></div>
          {/* The actual count is the authority; the plan is a note beside it (plannedPresentation). */}
          <div title={plan.title}><dd className="num">{run.agent_count} <small>{plan.text}</small></dd><dt>{t.agentsActual}</dt></div>
        </dl>
      </div>
      <section className="d-panel d-block" aria-label={t.summary}>
        <h3>{t.summary}</h3>
        <p className="d-wf-summary">{run.summary || t.noSummary}</p>
        {result && <FoldBox label={t.result} section="result"><pre className="d-raw">{result}</pre></FoldBox>}
      </section>
      <section className="d-panel d-block" aria-label={t.swimLane}>
        <h3>{t.swimLane}{isLiveStatus(run.status) && <span className="d-live-dot" aria-hidden="true" />}</h3>
        {/* With agents the lanes are grouped by phase; without, the phases are all there is to show. */}
        {agents.length === 0 && phaseLine(run) && <p className="d-meta" aria-label={t.phases}>{phaseLine(run)}</p>}
        <PhaseSwimLane run={run} agents={agents} />
      </section>
      <section className="d-panel d-block" aria-label={t.agentList}>
        <h3>{t.agentList}<span className="num"> {agents.length}</span></h3>
        <AgentTable agents={agents} t={t} />
      </section>
      <FoldBox label={t.runInfo} section="run-info">
        <dl className="d-setfacts">
          <div><dt>{t.runId}</dt><dd className="font-mono">{run.wf_id}</dd></div>
          {run.last_activity_at && <div><dt>{t.lastActivity}</dt><dd>{formatDateTimeSystemLocale(run.last_activity_at)}</dd></div>}
          {run.script_path && <div><dt>{t.script}</dt><dd className="font-mono">{run.script_path}</dd></div>}
          {run.source && <div><dt>{t.source}</dt><dd>{sourceName(t, run.source)}</dd></div>}
        </dl>
      </FoldBox>
    </div>
  );
}
