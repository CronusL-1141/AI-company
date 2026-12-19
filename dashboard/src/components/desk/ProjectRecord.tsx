import type { ReactNode } from 'react';
import { Link } from 'react-router-dom';
import type { TaskWallDigest } from '@/types';
import { useReports } from '@/api/reports';
import { useWorkflows } from '@/api/workflows';
import { activityLabel } from '@/components/tasks/TaskCard';
import { RunStatusBadge } from '@/components/workflows/RunStatus';
import { useT } from '@/i18n';
import { originParam } from '@/lib/nodes';
import { cn } from '@/lib/utils';
import { useNodeFilter } from '@/stores/nodeFilter';
import { ago } from './deskModel';

const SHOWN = 5;
const taskHref = (projectId: string, taskId: string) => `/tasks?${new URLSearchParams({ project: projectId, task: taskId })}`;

/** A titled list of rows that lead on; `two`: rows of a title and an end (when, state), not when-how-what. */
function Feed({ title, more, two, children }: { title: string; more?: string; two?: boolean; children: ReactNode }) {
  const desk = useT().desk;
  return (
    <div className="d-block">
      <h3 className="d-phead">{title}{more && <Link className="to" to={more}>{desk.seeAll}</Link>}</h3>
      <div className={cn('d-feed', two && 'two')}>{children}</div>
    </div>
  );
}

/** The week's pace on the wall: put up, closed, stale, failed; a number not read is left out. */
export function Pace({ digest }: { digest: TaskWallDigest | undefined }) {
  const pace = useT().desk.pace;
  if (!digest) return null;
  const parts = [pace.created(digest.created_7d), pace.closed(digest.closed_7d)];
  if (digest.stale_running) parts.push(pace.stale(digest.stale_running));
  if (digest.by_status.failed) parts.push(pace.failed(digest.by_status.failed));
  return <p className="d-meta num">{parts.map((part) => <span key={part}>{part}</span>)}</p>;
}

/** What moved last on the project's tasks: when, how (a decision, progress, started...), which task. */
export function RecentActivity({ projectId, digest, now }: { projectId: string; digest: TaskWallDigest | undefined; now: number }) {
  const t = useT();
  const rows = (digest?.recent ?? []).slice(0, SHOWN);
  if (rows.length === 0) return null;
  return (
    <Feed title={t.desk.recentActivity} more={`/tasks?${new URLSearchParams({ project: projectId })}`}>
      {rows.map((item) => (
        <Link key={`${item.id}-${item.activity_at}`} className="d-fi" to={taskHref(projectId, item.id)}>
          <time className="num" dateTime={item.activity_at}>{ago(item.activity_at, now, t.desk)}</time>
          <b>{activityLabel(item.activity_kind, item.activity_memo_type, t)}</b>
          <span className="cut">{item.title}</span>
        </Link>
      ))}
    </Feed>
  );
}

/** The project's latest reports and workflow runs (those of the machine chosen in the header, as on their page), each a way to its own page. */
export function ProjectWork({ projectId, now }: { projectId: string; now: number }) {
  const desk = useT().desk;
  const reports = useReports({ projectId, limit: SHOWN }).data ?? [];
  const node = useNodeFilter((state) => state.node);
  const runs = useWorkflows({ project_id: projectId, limit: SHOWN, ...originParam(node) }).data ?? [];
  if (reports.length === 0 && runs.length === 0) return null;
  return (
    <div className="d-sides">
      {reports.length > 0 && (
        <div>
          <Feed two title={desk.recentReports} more={`/reports?${new URLSearchParams({ project: projectId })}`}>
            {reports.map((report) => (
              <Link key={report.id} className="d-fi" to={`/reports?${new URLSearchParams({ project: projectId, report: report.id })}`}>
                <span className="cut">{report.title || report.topic}</span>
                <time className="num" dateTime={report.date}>{ago(report.date, now, desk)}</time>
              </Link>
            ))}
          </Feed>
        </div>
      )}
      {runs.length > 0 && (
        <div>
          <Feed two title={desk.recentWorkflows} more={`/workflows?${new URLSearchParams({ project: projectId })}`}>
            {runs.map((run) => (
              <Link key={run.id} className="d-fi" to={`/workflows/${encodeURIComponent(run.wf_id)}`}>
                <span className="cut">{run.name}</span>
                <span className="d-fi-end"><RunStatusBadge status={run.status} /><time className="num" dateTime={run.updated_at}>{ago(run.updated_at, now, desk)}</time></span>
              </Link>
            ))}
          </Feed>
        </div>
      )}
    </div>
  );
}
