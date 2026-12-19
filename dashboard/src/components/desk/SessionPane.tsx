import { useState } from 'react';
import { Link } from 'react-router-dom';
import { Check } from 'lucide-react';
import { useAgentActivities } from '@/api/activities';
import type { Overview, OverviewSession } from '@/api/overview';
import { useT } from '@/i18n';
import { readableHarness } from '@/lib/agentPresentation';
import { serverTimeMs } from '@/lib/datetime';
import { Bot } from './Bot';
import { ago, clockTime, pickHref, sessionDoing, sinceStart, span, toolDoing } from './deskModel';
import { SessionName } from './SessionName';
import { FoldToggle } from './Fold';

const STEPS = 4;

/** A picked session: who it is, its helpers at work (else its own last steps), and the helpers done. */
export function SessionPane({ session, overview, now }: { session: OverviewSession; overview: Overview; now: number }) {
  const t = useT();
  const desk = t.desk;
  const [finishedOpen, setFinishedOpen] = useState(false);
  // The helpers at work and the latest finished come with their counts, from the same members.
  const crew = session.subagents_working ?? [];
  const steps = useAgentActivities(crew.length === 0 ? session.leader_id ?? undefined : undefined, STEPS);
  const project = overview.projects.find((p) => p.project_id === session.project_id);
  const since = sinceStart(session, now, desk);
  const finished = session.subagents_finished ?? [];
  const finishedCount = session.subagents_done ?? 0;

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
          {crew.map((helper) => (
            <div key={helper.agent_id} className="d-mate">
              <Bot harness={helper.harness ?? session.harness} />
              <div>
                <span className="cut">{helper.title}</span>
                <small className="num">
                  {desk.doing[toolDoing(helper.last_tool)]} · {span(now - serverTimeMs(helper.started_at), desk)}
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
          <FoldToggle open={finishedOpen} onToggle={() => setFinishedOpen(!finishedOpen)}><span>{desk.finished(finishedCount)}</span></FoldToggle>
          {finishedOpen && (
            <ul className="d-gone">
              {finished.map((helper) => (
                <li key={helper.agent_id} className="d-done-row">
                  {helper.state === 'ended_unreported' ? <span className="unreported" /> : <Check aria-hidden="true" />}
                  <span className="cut">{helper.title}</span>
                  <time className="num" dateTime={helper.last_active_at ?? undefined}>{ago(helper.last_active_at, now, desk)}</time>
                </li>
              ))}
              {finishedCount > finished.length && (
                <li className="d-done-row">
                  {/* The whole session, its finished ones only: every one of the count, whenever it worked. */}
                  <Link to={`/sessions/${encodeURIComponent(session.session_id)}?span=all&only=finished`}>{desk.allFinished(finishedCount)}</Link>
                </li>
              )}
            </ul>
          )}
        </div>
      )}
    </>
  );
}
