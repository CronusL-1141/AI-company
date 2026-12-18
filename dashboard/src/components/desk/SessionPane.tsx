import { useState } from 'react';
import { Link } from 'react-router-dom';
import { Check, ChevronRight } from 'lucide-react';
import { useAgentActivities } from '@/api/activities';
import { useSessionLanes, type Lane } from '@/api/execution';
import type { Overview, OverviewSession } from '@/api/overview';
import { useT } from '@/i18n';
import { readableHarness } from '@/lib/agentPresentation';
import { serverTimeMs } from '@/lib/datetime';
import { Bot } from './Bot';
import { ago, clockTime, pickHref, sessionDoing, sinceStart, span, toolDoing } from './deskModel';
import { SessionName } from './SessionName';

const STEPS = 4;
const FINISHED_SHOWN = 6;

const isLive = (lane: Lane) => lane.state === 'running' || lane.state === 'idle';

/** A picked session: who it is, its helpers at work (else its own last steps), and the helpers done. */
export function SessionPane({ session, overview, now }: { session: OverviewSession; overview: Overview; now: number }) {
  const t = useT();
  const desk = t.desk;
  const [finishedOpen, setFinishedOpen] = useState(false);
  // Its lanes only when it may have helpers to show.
  const helped = session.subagents_running !== 0 || session.subagents_done !== 0;
  const lanes = useSessionLanes(helped ? session.session_id : '', null);
  const subagents = lanes.data?.pages.flatMap((page) => page.lanes).filter((lane) => lane.kind === 'subagent') ?? [];
  const crew = subagents.filter(isLive);
  const finished = subagents.filter((lane) => !isLive(lane))
    .sort((a, b) => serverTimeMs(b.last_active_at) - serverTimeMs(a.last_active_at));
  const steps = useAgentActivities(crew.length === 0 ? session.leader_id ?? undefined : undefined, STEPS);
  const project = overview.projects.find((p) => p.project_id === session.project_id);
  const since = sinceStart(session, now, desk);
  const finishedCount = session.subagents_done ?? finished.length;

  return (
    <>
      <header>
        <Bot harness={session.harness} />
        <div className="d-ttl">
          <h2><SessionName session={session} /></h2>
          <p className="d-meta num">
            {project && <Link className="to" to={pickHref({ kind: 'project', id: project.project_id })}>{project.name}</Link>}
            <span>{readableHarness(session.harness, t.agentLive.harnessUnknown)}</span>
            <span>{sessionDoing(session, desk)}</span>
            {since && <span>{since}</span>}
          </p>
        </div>
      </header>
      {crew.length > 0 && (
        <div className="d-crew">
          {crew.map((lane) => (
            <div key={lane.agent_id} className="d-mate">
              <Bot harness={lane.harness ?? session.harness} />
              <div>
                <span className="cut">{lane.title}</span>
                <small className="num">
                  {desk.doing[toolDoing(lane.last_tool)]} · {span(now - serverTimeMs(lane.started_at), desk)}
                </small>
              </div>
            </div>
          ))}
        </div>
      )}
      {crew.length === 0 && (steps.data?.data.length ?? 0) > 0 && (
        <ol className="d-log" aria-label={desk.recentSteps}>
          {steps.data?.data.map((step) => (
            <li key={step.id}>
              <time className="num" dateTime={step.timestamp}>{clockTime(step.timestamp)}</time>
              <b>{desk.doing[toolDoing(step.tool_name)]}</b>
              <code className="cut">{step.input_summary}</code>
            </li>
          ))}
        </ol>
      )}
      {finishedCount > 0 && (
        <div className="d-wrapup">
          <button type="button" className="d-fold" aria-expanded={finishedOpen} onClick={() => setFinishedOpen(!finishedOpen)}>
            <ChevronRight aria-hidden="true" /><span>{desk.finished(finishedCount)}</span>
          </button>
          {finishedOpen && (
            <ul className="d-gone">
              {finished.slice(0, FINISHED_SHOWN).map((lane) => (
                <li key={lane.agent_id} className="d-done-row">
                  {lane.state === 'ended_unreported' ? <span className="unreported" /> : <Check aria-hidden="true" />}
                  <span className="cut">{lane.title}</span>
                  <time className="num" dateTime={lane.last_active_at ?? undefined}>{ago(lane.last_active_at, now, desk)}</time>
                </li>
              ))}
              {finishedCount > FINISHED_SHOWN && (
                <li className="d-done-row">
                  <Link to={`/sessions/${encodeURIComponent(session.session_id)}`}>{desk.allFinished(finishedCount)}</Link>
                </li>
              )}
            </ul>
          )}
        </div>
      )}
    </>
  );
}
