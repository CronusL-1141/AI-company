import type { ReactNode } from 'react';
import { Link } from 'react-router-dom';
import type { Overview } from '@/api/overview';
import { useProjectDigest } from '@/api/tasks';
import { wallHref } from '@/components/tasks/wallAddress';
import { useT } from '@/i18n';
import { figures, span } from './deskModel';
import { PaneUsage } from './PaneUsage';
import { Pace, ProjectWork, RecentActivity } from './ProjectRecord';
import { SessionRow } from './SessionRow';
import { FiguresToWall } from './ToWall';

const DAY_MS = 86_400_000;

function Block({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className="d-block">
      <h3>{title}</h3>
      <div className="d-cells">{children}</div>
    </div>
  );
}

/**
 * A picked project: where its tasks stand and the week's pace; its sessions at work and what moved last;
 * what is on hold and what comes next; its latest reports and workflow runs; then its usage.
 */
export function ProjectPane({ projectId, overview, now }: { projectId: string; overview: Overview; now: number }) {
  const { desk, nav } = useT();
  const digest = useProjectDigest(projectId).data;
  const project = overview.projects.find((p) => p.project_id === projectId);
  const sessions = overview.sessions?.filter((s) => s.project_id === projectId) ?? [];
  const blocked = overview.blocked?.filter((task) => task.project_id === projectId) ?? [];
  const next = overview.next?.filter((task) => task.project_id === projectId) ?? [];
  if (!project) return null;
  const activity = <RecentActivity projectId={projectId} digest={digest} now={now} />;
  return (
    <>
      <header>
        <div className="d-ttl"><h2>{project.name}</h2></div>
        <div className="d-acts-row">
          <Link className="d-btn" to={wallHref(projectId)}>{nav.tasks}</Link>
          <Link className="d-btn" to={`/projects/${encodeURIComponent(projectId)}`}>{desk.openProject}</Link>
        </div>
      </header>
      <FiguresToWall projectId={projectId} counts={figures(overview, projectId)} />
      <Pace digest={digest} />
      <div className="d-sides">
        <div>
          {sessions.length > 0 && (
            <Block title={desk.running}>
              {sessions.map((session) => <SessionRow key={session.session_id} session={session} now={now} />)}
            </Block>
          )}
          {activity}
        </div>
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
      <ProjectWork projectId={projectId} now={now} />
      <PaneUsage projectId={projectId} />
    </>
  );
}
