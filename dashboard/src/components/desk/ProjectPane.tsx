import type { ReactNode } from 'react';
import { Link } from 'react-router-dom';
import type { Overview } from '@/api/overview';
import { useT } from '@/i18n';
import { Bot } from './Bot';
import { Figures } from './Figures';
import { figures, pickHref, sessionDoing, sinceStart, span } from './deskModel';
import { SessionName } from './SessionName';

const DAY_MS = 86_400_000;

function Block({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className="d-block">
      <h3>{title}</h3>
      <div className="d-cells">{children}</div>
    </div>
  );
}

/** A picked project: where its tasks stand, who is at work in it, what is stuck and what comes next. */
export function ProjectPane({ projectId, overview, now }: { projectId: string; overview: Overview; now: number }) {
  const desk = useT().desk;
  const project = overview.projects.find((p) => p.project_id === projectId);
  const counts = figures(overview, projectId);
  const sessions = overview.sessions?.filter((s) => s.project_id === projectId) ?? [];
  const blocked = overview.blocked?.filter((task) => task.project_id === projectId) ?? [];
  const next = overview.next?.filter((task) => task.project_id === projectId) ?? [];
  if (!project) return null;
  return (
    <>
      <header>
        <div className="d-ttl"><h2>{project.name}</h2></div>
        <Link className="d-btn" to={`/projects/${encodeURIComponent(projectId)}`}>{desk.openProject}</Link>
      </header>
      <Figures counts={counts} />
      {(sessions.length > 0 || blocked.length > 0 || next.length > 0) && (
        <div className="d-sides">
          {sessions.length > 0 && (
            <div>
              <Block title={desk.running}>
                {sessions.map((session) => (
                  <Link key={session.session_id} className="d-cell" to={pickHref({ kind: 'session', id: session.session_id })}>
                    <Bot harness={session.harness} />
                    <span className="d-what">
                      <strong className="cut"><SessionName session={session} /></strong>
                      <small className="num">
                        {[sessionDoing(session, desk), sinceStart(session, now, desk)].filter(Boolean).join(' · ')}
                      </small>
                    </span>
                  </Link>
                ))}
              </Block>
            </div>
          )}
          {(blocked.length > 0 || next.length > 0) && (
            <div>
              {blocked.length > 0 && (
                <Block title={desk.stuckBlock}>
                  {blocked.map((task) => (
                    <div key={task.id} className="d-cell">
                      <span className="d-what">
                        <strong className="cut">{task.title}</strong>
                        {task.reason && <small className="cut">{task.reason}</small>}
                      </span>
                      <span className="d-tag bad num">{span(task.blocked_days * DAY_MS, desk)}</span>
                    </div>
                  ))}
                </Block>
              )}
              {next.length > 0 && (
                <Block title={desk.next}>
                  {next.map((task) => <div key={task.id} className="d-next"><strong className="cut">{task.title}</strong></div>)}
                </Block>
              )}
            </div>
          )}
        </div>
      )}
    </>
  );
}
