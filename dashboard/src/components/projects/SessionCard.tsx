import { Link } from 'react-router-dom';
import type { SummarySession } from '@/api/projects';
import { Bot, hostClass } from '@/components/desk/Bot';
import { ContextWatermarkBar } from '@/components/shared/ContextWatermarkBar';
import { LiveIndicator } from '@/components/shared/LiveIndicator';
import { NodeBadge } from '@/components/sync/NodeBadge';
import { useT } from '@/i18n';
import { agentKindLabel, sessionName } from '@/lib/agentPresentation';
import { formatDateTime } from '@/lib/datetime';
import { cn } from '@/lib/utils';
import { AgentStatusBadge } from './statusBadges';
import { FoldBox } from '@/components/desk/Fold';

/** Where what is shown about a session comes from: first and last record, the source of its state, its tasks. */
export function SessionEvidence({ session }: { session: SummarySession }) {
  const t = useT();
  const d = t.projectDetail;
  const source = session.status_source;
  const sourceLabel = source === 'cc_registry' ? d.sessionSourceRegistry
    : source === 'db_observation' ? d.sessionSourceDatabase
      : source === 'activity_only' ? d.sessionSourceActivity
        : source === 'codex_rollout' ? d.sessionSourceRollout
          : source === 'identity_only' ? d.sessionSourceIdentity
            : source === 'remote_observation' ? t.sync.lastKnown(
              session.last_active_at ? formatDateTime(session.last_active_at) : d.sessionUnknown)
              : d.sessionUnknown;
  return (
    <div className="d-evidence">
      {session.origin_node !== undefined && <NodeBadge origin={session.origin_node} />}
      <span>{d.sessionFirstObserved}: {session.started_at ? formatDateTime(session.started_at) : d.sessionUnknown}</span>
      <span>{d.sessionLastActivity}: {session.last_active_at ? formatDateTime(session.last_active_at) : d.sessionUnknown}</span>
      <span>{d.sessionStateSource}: {sourceLabel}</span>
      {session.in_flight_task_ids?.map((id) => <span key={id} className="font-mono" title={id}>{id.slice(0, 8)}</span>)}
    </div>
  );
}

/** A session's name with its host, model and state: the head of its card. */
export function SessionHead({ session }: { session: SummarySession }) {
  const t = useT();
  const busy = session.activity_state === 'busy';
  return (
    <div className="d-sess-head">
      <Bot harness={session.harness} mood={busy ? 'open' : 'shut'} />
      <div className="d-ttl">
        <h3 title={session.title || session.name}>{sessionName(session, t.agentLive.sessionLeader, t.agentLive.unnamedAgent)}</h3>
        <p className="d-meta">
          <span>{agentKindLabel({ ...session, role: 'leader' }, t.agentLive.harnessUnknown)}</span>
          <span>{session.model || '—'}</span>
          <span className="inline-flex items-center gap-1.5"><AgentStatusBadge status={session.activity_state} />{busy && <LiveIndicator />}</span>
        </p>
      </div>
    </div>
  );
}

/** What the session is on (its current task, the running tasks tied to it), its id and context, and its evidence folded. */
export function SessionFacts({ session }: { session: SummarySession }) {
  const t = useT();
  const d = t.projectDetail;
  return (
    <>
      <dl className="d-facts">
        <div><dt>{d.agentCurrentTask}</dt><dd>{session.current_task || d.sessionCurrentTaskUnrecorded}</dd></div>
        <div><dt title={d.linkedTasksHint}>{d.inFlightTasks}</dt><dd className="num">{session.in_flight_tasks ?? d.sessionUnknown}</dd></div>
        <div className="wide"><dt>{d.agentSession}</dt><dd className="font-mono text-xs break-all">{session.session_id || d.noActiveSession}</dd></div>
      </dl>
      <ContextWatermarkBar watermark={session} className="max-w-xs" />
      <FoldBox label={d.sessionEvidence}><SessionEvidence session={session} /></FoldBox>
    </>
  );
}

/** A session at work with no team of its own on this page. */
export function SessionCard({ session }: { session: SummarySession }) {
  const t = useT();
  return (
    <article className={cn('d-pane d-sess', hostClass(session.harness))} aria-label={sessionName(session, t.agentLive.sessionLeader, t.agentLive.unnamedAgent)}>
      <header>
        <SessionHead session={session} />
        {session.session_id && <Link className="d-btn" to={`/sessions/${session.session_id}`}>{t.projectDetail.viewSwimlane}</Link>}
      </header>
      <SessionFacts session={session} />
    </article>
  );
}
