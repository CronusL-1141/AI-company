import { Fragment, useState, type ReactNode } from 'react';
import { Link } from 'react-router-dom';
import { ChevronRight } from 'lucide-react';
import type { Overview, OverviewSession } from '@/api/overview';
import { useT } from '@/i18n';
import { Bot } from './Bot';
import { DENSE_AFTER, groupRuns, pickHref, sessionDoing, sessionsKnown, sinceStart, stuckOf, type Selection } from './deskModel';
import { SessionName } from './SessionName';

interface Props {
  overview: Overview;
  /** What the overview shows on its right; nothing is marked elsewhere. */
  selection: Selection;
  now: number;
  /** On a phone the picked one opens in place, under its row. */
  inline?: ReactNode;
}

/** The projects, each with its sessions at work; the projects without any folded below them. */
export function RunList({ overview, selection, now, inline }: Props) {
  const desk = useT().desk;
  const [quietOpen, setQuietOpen] = useState<boolean | null>(null);
  const { busy, quiet } = groupRuns(overview);
  const isOn = (kind: 'session' | 'project', id: string) => selection?.kind === kind && selection.id === id;
  const after = (on: boolean) => on && inline ? <div className="d-inline">{inline}</div> : null;

  const project = (id: string) => {
    const name = overview.projects.find((p) => p.project_id === id)?.name ?? id;
    const stuck = stuckOf(overview, id);
    const on = isOn('project', id);
    return (
      <Fragment key={id}>
        <Link className="d-pname" to={pickHref({ kind: 'project', id })} aria-current={on ? 'true' : undefined}>
          <span className="cut">{name}</span>
          {stuck ? <span className="d-tag bad">{desk.stuck(stuck)}</span> : null}
        </Link>
        {after(on)}
      </Fragment>
    );
  };
  const run = (session: OverviewSession) => {
    const on = isOn('session', session.session_id);
    const since = sinceStart(session, now, desk);
    return (
      <Fragment key={session.session_id}>
        <Link className="d-run" to={pickHref({ kind: 'session', id: session.session_id })} aria-current={on ? 'true' : undefined}>
          <Bot harness={session.harness} />
          <span className="d-what">
            <strong data-tip=""><SessionName session={session} /></strong>
            <small className="num">
              {sessionDoing(session, desk)}
              {since && <em> · {since}</em>}
            </small>
          </span>
        </Link>
        {after(on)}
      </Fragment>
    );
  };
  const names = <div className="d-quiet">{quiet.map(project)}</div>;

  // Without every source of the sessions, no project can be said to have none.
  if (!sessionsKnown(overview) || (!overview.sessions_complete && busy.length === 0)) {
    return <div className="d-quiet">{overview.projects.map((p) => project(p.project_id))}</div>;
  }
  const open = quietOpen ?? (overview.sessions?.length ?? 0) <= DENSE_AFTER;
  const quietStuck = quiet.reduce((total, id) => total + (stuckOf(overview, id) ?? 0), 0);
  const rest = busy.length === 0 || !overview.sessions_complete ? names : quiet.length > 0 && (
    <div className="d-aside">
      <button type="button" className="d-fold" aria-expanded={open} onClick={() => setQuietOpen(!open)}>
        <ChevronRight aria-hidden="true" />{desk.quietProjects(quiet.length)}
      </button>
      {open ? names : quietStuck > 0 && <span className="d-tag bad">{desk.stuck(quietStuck)}</span>}
    </div>
  );
  return (
    <>
      {busy.map((group) => (
        <section key={group.projectId} className="d-grp">
          {project(group.projectId)}
          {group.sessions.map(run)}
        </section>
      ))}
      {rest}
    </>
  );
}
