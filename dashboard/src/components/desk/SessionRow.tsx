import { Link } from 'react-router-dom';
import type { OverviewSession } from '@/api/overview';
import { useT } from '@/i18n';
import { readableHarness } from '@/lib/agentPresentation';
import { serverTimeMs } from '@/lib/datetime';
import { Bot } from './Bot';
import { sessionDoing, sinceStart, span, toolDoing } from './deskModel';
import { SessionName } from './SessionName';

/**
 * A session at work in a project's pane: who it is and for how long, then its helpers at work on one
 * line (each named with what it does on hover), and the way to the ones done.
 */
export function SessionRow({ session, now }: { session: OverviewSession; now: number }) {
  const t = useT();
  const desk = t.desk;
  const crew = session.subagents_working ?? [];
  const done = session.subagents_done ?? 0;
  const meta = [readableHarness(session.harness, t.agentLive.harnessUnknown), sessionDoing(session, desk), sinceStart(session, now, desk)]
    .filter(Boolean).join(' · ');
  const helper = (h: (typeof crew)[number]) => `${h.title} · ${desk.doing[toolDoing(h.last_tool)]} · ${span(now - serverTimeMs(h.started_at), desk)}`;
  return (
    <div className="d-cell d-sess">
      <Bot harness={session.harness} />
      <span className="d-what">
        <strong className="cut" data-tip=""><SessionName session={session} /></strong>
        <small className="num">
          {meta}
          {done > 0 && (
            <> · <Link className="to" to={`/sessions/${encodeURIComponent(session.session_id)}?span=all&only=finished`}>{desk.finished(done)}</Link></>
          )}
        </small>
        {crew.length > 0 && <small className="cut d-crewline" title={crew.map(helper).join('\n')}>{crew.map((h) => h.title).join(' · ')}</small>}
      </span>
    </div>
  );
}
