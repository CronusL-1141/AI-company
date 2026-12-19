import { RelativeTime } from '@/components/shared/RelativeTime';
import { PriorityTag } from '@/components/tasks/PriorityTag';
import { useT } from '@/i18n';
import { cn } from '@/lib/utils';
import type { Task, TaskActivityKind } from '@/types';

export function statusConfig(status: string, t: ReturnType<typeof useT>) {
  const map: Record<string, { label: string; className: string }> = {
    pending: { label: t.taskCard.statusPending, className: 'bg-muted text-muted-foreground' },
    running: { label: t.taskCard.statusRunning, className: 'bg-info-soft text-info-ink' },
    blocked: { label: t.taskCard.statusBlocked, className: 'bg-destructive-soft text-destructive-ink' },
    completed: { label: t.taskCard.statusCompleted, className: 'bg-success-soft text-success-ink' },
    failed: { label: t.taskCard.statusFailed, className: 'bg-destructive-soft text-destructive-ink' },
  };
  return map[status] ?? { label: status, className: '' };
}

/** "decision", "closed", ...: what the task's latest work action was. */
export function activityLabel(
  kind: TaskActivityKind | undefined,
  memoType: string | undefined,
  t: ReturnType<typeof useT>,
): string {
  if (kind === 'memo') {
    const memo: Record<string, string> = {
      progress: t.tasks.memoProgress,
      decision: t.tasks.memoDecision,
      issue: t.tasks.memoIssue,
      summary: t.tasks.memoSummary,
    };
    return memo[memoType ?? ''] ?? t.tasks.memoOther;
  }
  const map: Record<string, string> = {
    created: t.tasks.kindCreated,
    started: t.tasks.kindStarted,
    blocked: t.tasks.kindBlocked,
    reopened: t.tasks.kindReopened,
    failed: t.tasks.kindFailed,
    closed: t.tasks.kindClosed,
    subtask: t.tasks.kindSubtask,
  };
  return map[kind ?? 'created'] ?? '';
}

/**
 * One wall card: title (two lines) and priority, one line of "status · latest activity · who"
 * with how long it is stale or stuck, and one line of its latest word (progress, else its note).
 * The rest (description, tags, the note when there is progress, every memo) is in the detail dialog.
 */
export function TaskCard({ task, onOpenTask, staleDays }: { task: Task; onOpenTask: (id: string) => void; staleDays: number }) {
  const t = useT();
  const sCfg = statusConfig(task.status, t);
  const stale = task.stale === true;
  const waitingChildren = task.waiting_user_subtasks ?? [];
  const days = (n: number | null | undefined) => Math.floor(n ?? 0);
  const open = () => onOpenTask(task.id);
  const latest = task.latest_progress ? `${t.taskManage.latest}: ${task.latest_progress.content}` : task.status_note;

  return (
    <div className="d-task-wrap">
      {task.parent_id && (
        <button type="button" className="d-parent cut" onClick={() => onOpenTask(task.parent_id!)}
          title={t.tasks.parentTask(task.parent_title || task.parent_id)}>
          {t.tasks.parentTask(task.parent_title || task.parent_id)}
        </button>
      )}
      <div
        className={cn('d-task', task.status === 'running' && !stale && 'doing', stale && 'stale', task.status === 'blocked' && 'stuck')}
        role="button"
        tabIndex={0}
        aria-label={task.title}
        onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); open(); } }}
        onClick={open}
      >
        <div className="top">
          <strong title={task.title}>{task.title}</strong>
          <PriorityTag priority={task.priority} />
        </div>
        <p className="m">
          <span className={cn('d-tag', sCfg.className)}>{sCfg.label}</span>
          <span className="cut">
            {task.status === 'pending' ? t.tasks.wallDays(days(task.wall_days)) : (
              <>
                {task.last_activity_at && <>{activityLabel(task.last_activity_kind, task.last_activity_memo_type, t)} <RelativeTime date={task.last_activity_at} /></>}
                {task.last_activity_by && <> · {task.last_activity_by}</>}
              </>
            )}
          </span>
          {task.subtask_progress && task.subtask_progress.total > 0 && (
            <span className="num">{t.taskManage.progress} {task.subtask_progress.completed}/{task.subtask_progress.total}</span>
          )}
          {stale && <span className="end warn" title={t.tasks.staleDefinition(staleDays)}>{t.tasks.staleDays(days(task.idle_days))}</span>}
          {task.status === 'blocked' && task.blocked_days != null && (
            <span className="end bad">{t.tasks.blockedDays(days(task.blocked_days))}</span>
          )}
        </p>
        {/* Its warnings in their tone (pages.css .d-task .warn, .bad): rose waits on the user, amber has lost its executor. */}
        {task.waiting_on?.kind === 'user' && <p className="n bad">{t.taskManage.waitingUser}: {task.waiting_on.reason}</p>}
        {task.executor_stopped && task.status !== 'completed' && <p className="n warn">{t.taskManage.stopped}</p>}
        {latest && <p className="n" title={latest}>{latest}</p>}
      </div>
      {waitingChildren.length > 0 && (
        <section className="d-waiting" aria-label={t.taskManage.waitingChildren}>
          <h5>{t.taskManage.waitingChildren} ({waitingChildren.length})</h5>
          {waitingChildren.map((child) => (
            <button key={child.id} type="button" className="d-row" onClick={() => onOpenTask(child.id)}>
              <span className="d-what">
                <strong>{child.title}</strong>
                {child.waiting_on?.reason && <small>{child.waiting_on.reason}</small>}
              </span>
            </button>
          ))}
        </section>
      )}
    </div>
  );
}
