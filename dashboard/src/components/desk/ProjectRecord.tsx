import type { ReactNode } from 'react';
import { Link } from 'react-router-dom';
import type { TaskWallDigest } from '@/types';
import { useReports } from '@/api/reports';
import { useWorkflows } from '@/api/workflows';
import { activityLabel } from '@/components/tasks/TaskCard';
import { taskHref, wallHref } from '@/components/tasks/wallAddress';
import { LoadFailed } from '@/components/usage-overview/LoadFailed';
import { RunStatusBadge } from '@/components/workflows/RunStatus';
import { useT } from '@/i18n';
import { originParam } from '@/lib/nodes';
import { cn } from '@/lib/utils';
import { useNodeFilter } from '@/stores/nodeFilter';
import { ago } from './deskModel';
import { FactsToWall } from './ToWall';

const SHOWN = 5;

/**
 * A titled list of rows that lead on, or what kept them from being read; `two`: rows of a title and an
 * end (when, state), not when-how-what.
 */
function Feed({ title, more, two, error, children }: {
  title: string; more?: string; two?: boolean; error?: Error | null; children?: ReactNode;
}) {
  const desk = useT().desk;
  return (
    <div className="d-block">
      <h3 className="d-phead">{title}{more && <Link className="to" to={more}>{desk.seeAll}</Link>}</h3>
      {error ? <LoadFailed error={error} /> : <div className={cn('d-feed', two && 'two')}>{children}</div>}
    </div>
  );
}

/** The newest few of a list as read: its rows, else why none were read (none read is not none there). */
function latest<T>({ data, error }: { data?: T[]; error: Error | null }) {
  const rows = data ?? [];
  const failed = rows.length === 0 ? error : null;
  return { rows, error: failed, shown: rows.length > 0 || !!failed };
}

/** The week's pace on the wall: put up, closed, stale, failed, a number not read left out; then the way to the wall. */
export function Pace({ projectId, digest }: { projectId: string; digest: TaskWallDigest | undefined }) {
  const pace = useT().desk.pace;
  const parts = digest ? [pace.created(digest.created_7d), pace.closed(digest.closed_7d)] : [];
  if (digest?.stale_running) parts.push(pace.stale(digest.stale_running));
  if (digest?.by_status.failed) parts.push(pace.failed(digest.by_status.failed));
  return <FactsToWall projectId={projectId}>{parts.map((part) => <span key={part}>{part}</span>)}</FactsToWall>;
}

/** What moved last on the project's tasks: when, how (a decision, progress, started...), which task. */
export function RecentActivity({ projectId, digest, now }: { projectId: string; digest: TaskWallDigest | undefined; now: number }) {
  const t = useT();
  const rows = (digest?.recent ?? []).slice(0, SHOWN);
  if (rows.length === 0) return null;
  return (
    <Feed title={t.desk.recentActivity} more={wallHref(projectId)}>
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

/**
 * The project's latest reports, and its latest workflow runs of the machine chosen in the header (as on their page),
 * each a way to its own page. A list that could not be read says so, under its title and its way to the whole list.
 */
export function ProjectWork({ projectId, now }: { projectId: string; now: number }) {
  const desk = useT().desk;
  const reports = latest(useReports({ projectId, limit: SHOWN }));
  const node = useNodeFilter((state) => state.node);
  const runs = latest(useWorkflows({ project_id: projectId, limit: SHOWN, ...originParam(node) }));
  if (!reports.shown && !runs.shown) return null;
  return (
    <div className="d-sides">
      {reports.shown && (
        <div>
          <Feed two title={desk.recentReports} more={`/reports?${new URLSearchParams({ project: projectId })}`} error={reports.error}>
            {reports.rows.map((report) => (
              <Link key={report.id} className="d-fi" to={`/reports?${new URLSearchParams({ project: projectId, report: report.id })}`}>
                <span className="cut">{report.title || report.topic}</span>
                <time className="num" dateTime={report.date}>{ago(report.date, now, desk)}</time>
              </Link>
            ))}
          </Feed>
        </div>
      )}
      {runs.shown && (
        <div>
          <Feed two title={desk.recentWorkflows} more={`/workflows?${new URLSearchParams({ project: projectId })}`} error={runs.error}>
            {runs.rows.map((run) => (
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
