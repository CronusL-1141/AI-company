import { useSearchParams } from 'react-router-dom';
import { Check } from 'lucide-react';
import type { Overview } from '@/api/overview';
import { Bot, hostClass } from '@/components/desk/Bot';
import { useMinuteClock } from '@/components/desk/clock';
import { ago, picked, pickFromSearch, sessionsKnown, type Selection } from '@/components/desk/deskModel';
import { ProjectPane } from '@/components/desk/ProjectPane';
import { RunList } from '@/components/desk/RunList';
import { SessionPane } from '@/components/desk/SessionPane';
import { useDeskOverview } from '@/components/desk/useDeskOverview';
import { Loading } from '@/components/shared/Loading';
import { PHONE, useMedia } from '@/hooks/useMedia';
import { useT } from '@/i18n';
import { serverTimeMs } from '@/lib/datetime';

const RECENT_SHOWN = 6;
const NEXT_SHOWN = 6;

/** Whatever is picked on the left, on a card of its own. */
function Pane({ overview, selection, now }: { overview: Overview; selection: NonNullable<Selection>; now: number }) {
  const session = selection.kind === 'session' ? overview.sessions?.find((s) => s.session_id === selection.id) : undefined;
  return (
    <section className={`d-pane ${session ? hostClass(session.harness) : ''}`}>
      {session ? <SessionPane key={session.session_id} session={session} overview={overview} now={now} />
        : <ProjectPane projectId={selection.id} overview={overview} now={now} />}
    </section>
  );
}

/** The tasks finished last, of the picked project or of all. */
function Recent({ overview, projectId, now }: { overview: Overview; projectId: string | null; now: number }) {
  const desk = useT().desk;
  const rows = (overview.done ?? []).filter((task) => !projectId || task.project_id === projectId)
    .sort((a, b) => serverTimeMs(b.completed_at) - serverTimeMs(a.completed_at)).slice(0, RECENT_SHOWN);
  if (rows.length === 0) return null;
  const project = projectId ? overview.projects.find((p) => p.project_id === projectId)?.name : null;
  return (
    <section className="d-recent">
      <h2 className="d-head">{desk.justDone}{project && <i className="cut">{project}</i>}</h2>
      <ul>
        {rows.map((task) => (
          <li key={task.id} className="d-done-row">
            <Check aria-hidden="true" />
            <span className="cut">{task.title}</span>
            <time className="num" dateTime={task.completed_at}>{ago(task.completed_at, now, desk)}</time>
          </li>
        ))}
      </ul>
    </section>
  );
}

/** Nothing picked: who is at work (nobody, if that is known), and what comes next. */
function Rest({ overview, idle }: { overview: Overview; idle: boolean }) {
  const desk = useT().desk;
  const next = (overview.next ?? []).slice(0, NEXT_SHOWN);
  return (
    <section className="d-rest">
      {idle && (
        <div className="d-idle">
          <div><Bot harness="claude-code" mood="shut" /><Bot harness="codex" mood="shut" /></div>
          <h2>{desk.idle}</h2>
        </div>
      )}
      {next.length > 0 && (
        <>
          <h2 className="d-head">{desk.next}</h2>
          <div className="d-cells">
            {next.map((task) => <div key={task.id} className="d-next"><strong className="cut">{task.title}</strong></div>)}
          </div>
        </>
      )}
    </section>
  );
}

/** The watch desk: the picked session or project, else who is idle and what comes next; then what was just done. */
export function DashboardPage() {
  const [search] = useSearchParams();
  const phone = useMedia(PHONE);
  const now = useMinuteClock();
  const { data, isPending } = useDeskOverview();
  // Unreachable: the frame says so, and keeps what it showed last.
  if (!data) return isPending ? <Loading /> : null;
  const selection = picked(data, pickFromSearch(search), phone);
  const pane = selection && <Pane overview={data} selection={selection} now={now} />;
  const idle = sessionsKnown(data) && data.sessions?.length === 0;
  const projectId = selection?.kind === 'project' ? selection.id : null;
  // On a phone the list is on the page (there is no rail) and the picked one opens under its row.
  const main = phone && !idle
    ? <div className="d-phone-runs"><RunList overview={data} selection={selection} now={now} inline={pane} /></div>
    : (!phone && pane) || <Rest overview={data} idle={idle} />;
  return (
    <div className="d-board">
      {main}
      <Recent overview={data} projectId={projectId} now={now} />
    </div>
  );
}
