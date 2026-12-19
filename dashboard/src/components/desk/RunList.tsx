import { Fragment, useState, type ReactNode } from 'react';
import { Link } from 'react-router-dom';
import type { Overview, OverviewSession } from '@/api/overview';
import { useT } from '@/i18n';
import { Bot } from './Bot';
import { DENSE_AFTER, figures, groupRuns, pickHref, sessionDoing, sessionsKnown, type Selection } from './deskModel';
import { FigureBar } from './Figures';
import { FoldToggle } from './Fold';
import { SessionName } from './SessionName';

interface Props {
  overview: Overview;
  /** What the overview shows on its right; nothing is marked elsewhere. */
  selection: Selection;
  /** On a phone the picked one opens in place, under its row. */
  inline?: ReactNode;
}

/**
 * One row a project, with its bar of four: the projects with sessions at work first, saying what runs,
 * the others folded below them, one per line. A project's sessions are shown in its pane.
 */
export function RunList({ overview, selection, inline }: Props) {
  const t = useT();
  const desk = t.desk;
  const [quietOpen, setQuietOpen] = useState<boolean | null>(null);
  const { busy, quiet } = groupRuns(overview);
  const name = (id: string) => overview.projects.find((p) => p.project_id === id)?.name ?? id;
  const row = (id: string, body: ReactNode, className: string) => {
    const on = selection?.id === id;
    return (
      <Fragment key={id}>
        <Link className={className} to={pickHref({ kind: 'project', id })} aria-current={on ? 'true' : undefined}>
          {body}
          <FigureBar counts={figures(overview, id)} mini />
        </Link>
        {on && inline ? <div className="d-inline">{inline}</div> : null}
      </Fragment>
    );
  };
  // A name cut short shows in full on hover (data-tip: the rail's useCutTip).
  const quietRow = (id: string) => row(id, <span className="cut" data-tip="">{name(id)}</span>, 'd-pname');
  const busyRow = (id: string, sessions: OverviewSession[]) => row(id, (
    <>
      <Bot harness={sessions[0].harness} />
      <span className="d-what">
        <strong className="cut" data-tip="">{name(id)}</strong>
        <small className="cut num" data-tip="">
          {sessions.length === 1
            ? <><SessionName session={sessions[0]} /> · {sessionDoing(sessions[0], desk)}</>
            : t.projects.sessionsRunning(sessions.length)}
        </small>
      </span>
    </>
  ), 'd-run');
  const names = <div className="d-quiet">{quiet.map(quietRow)}</div>;

  // Without every source of the sessions, no project can be said to have none.
  if (!sessionsKnown(overview) || (!overview.sessions_complete && busy.length === 0)) {
    return <div className="d-quiet">{overview.projects.map((p) => quietRow(p.project_id))}</div>;
  }
  const open = quietOpen ?? (overview.sessions?.length ?? 0) <= DENSE_AFTER;
  const rest = busy.length === 0 || !overview.sessions_complete ? names : quiet.length > 0 && (
    <div className="d-aside">
      <FoldToggle open={open} onToggle={() => setQuietOpen(!open)}>{desk.quietProjects(quiet.length)}</FoldToggle>
      {open && names}
    </div>
  );
  return (
    <>
      {busy.map((group) => busyRow(group.projectId, group.sessions))}
      {rest}
    </>
  );
}
