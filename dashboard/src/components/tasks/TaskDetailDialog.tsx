import type { TaskWarningNotice } from '@/lib/task-warnings';
import { TaskWarnings } from './TaskWarnings';
import { useState } from 'react';
import { SessionLaunchButton } from '@/components/session-launch/SessionLaunchButton';
import { useProject } from '@/api/projects';
import { Button } from '@/components/ui/button';
import { useWriteTask, useTaskSubtasks, type TaskWriteResponse } from '@/api/tasks';
import { TaskEditor } from './TaskEditor';
import { TaskWriteFeedback } from './TaskWriteFeedback';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
} from '@/components/ui/dialog';
import { statusConfig, priorityConfig } from './TaskCard';
import { useTaskMemo } from '@/api/taskMemo';
import type { MemoEntry } from '@/api/taskMemo';
import { useT } from '@/i18n';
import type { Task } from '@/types';
import { formatDateTime, formatTime } from '@/lib/datetime';
import { categoryTag } from '@/lib/seriesColours';
import { cn } from '@/lib/utils';

function TaskLaunchAction({ task, projectId }: { task: Task; projectId: string }) {
  const { data } = useProject(projectId);
  const cwd = data?.data.root_path;
  return cwd ? <SessionLaunchButton cwd={cwd} task={task} /> : null;
}

export function TaskDetailDialog({
  task,
  open,
  onOpenChange,
  ready = true,
  loadError,
  onOpenTask,
  onWritten,
  warningNotice,
  onDismissWarnings,
}: {
  task: Task | null;
  onOpenTask: (id: string) => void;
  onWritten: (response: TaskWriteResponse) => void;
  warningNotice: TaskWarningNotice | null;
  onDismissWarnings: () => void;
  ready?: boolean;
  loadError?: Error | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const t = useT();
  const [editing, setEditing] = useState(false);
  const complete = useWriteTask(true);
  const children = useTaskSubtasks(task?.id ?? '', open && !task?.parent_id);
  const { data: memoData } = useTaskMemo(task?.id);
  const memos: MemoEntry[] = memoData?.data ?? [];

  if (!task) return null;
  const finish = (revision = task.revision) => complete.mutate({ id: task.id, expected_revision: revision }, { onSuccess: onWritten });
  const sCfg = statusConfig(task.status, t);
  const pCfg = priorityConfig(task.priority, t);

  const HORIZON_LABEL: Record<string, string> = {
    short: t.taskDetail.horizonShort,
    mid: t.taskDetail.horizonMid,
    long: t.taskDetail.horizonLong,
  };

  const MEMO_TYPE_STYLE: Record<string, { label: string; className: string }> = {
    progress: { label: t.taskDetail.memoTypeProgress, className: 'bg-info-soft text-info-ink' },
    decision: { label: t.taskDetail.memoTypeDecision, className: categoryTag(7) },
    issue: { label: t.taskDetail.memoTypeIssue, className: 'bg-destructive-soft text-destructive-ink' },
    summary: { label: t.taskDetail.memoTypeSummary, className: 'bg-success-soft text-success-ink' },
  };

  const subtasks = children.data?.data.subtasks ?? [];
  const facts: Array<[string, React.ReactNode]> = [
    [t.taskDetail.fieldHorizon, HORIZON_LABEL[task.horizon] ?? task.horizon],
    ...(task.score != null ? [[t.taskDetail.fieldScore, <span key="score" className="num">{task.score.toFixed(1)}</span>] as [string, React.ReactNode]] : []),
    ...(task.team_name ? [[t.taskDetail.fieldTeam, task.team_name] as [string, React.ReactNode]] : []),
    ...(task.assigned_to ? [[t.taskDetail.fieldAssignedTo, task.assigned_to] as [string, React.ReactNode]] : []),
    ...(task.depends_on?.length ? [[t.taskManage.dependencies, <span key="deps" className="break-all">{task.depends_on.join(', ')}</span>] as [string, React.ReactNode]] : []),
  ];

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      {/* Capped height with its own scroll: a long description outgrows the viewport,
          and a fixed-positioned popup cannot be scrolled to reach what it pushes off-screen */}
      <DialogContent className="d-task-dialog sm:max-w-xl max-h-[85vh] overflow-y-auto">
        <DialogHeader className="min-w-0 pr-6">
          <DialogTitle className="min-w-0 break-words text-base leading-snug">{task.title}</DialogTitle>
          <DialogDescription className="flex flex-wrap items-center gap-1.5">
            <span className={cn('d-tag', sCfg.className)}>{sCfg.label}</span>
            <span className={cn('d-tag', pCfg.className)}>{pCfg.label}</span>
            <span className="font-mono text-xs break-all" title={task.id}>ID: {task.id}</span>
          </DialogDescription>
        </DialogHeader>

        {loadError && <p role="alert" className="text-sm text-destructive-ink">{t.common.loadFailed(loadError.message)}</p>}
        {!ready && !loadError && <p role="status" className="text-xs text-muted-foreground">{t.common.loading}</p>}
        <div className="flex flex-wrap gap-2">
          {!editing && task.status !== 'completed' && <Button type="button" disabled={complete.isPending || !ready} onClick={() => finish()}>{t.taskManage.complete}</Button>}
          <Button type="button" variant="outline" disabled={!ready} onClick={() => setEditing(!editing)}>{t.taskManage.edit}</Button>
          {open && ready && !editing && task.project_id && <TaskLaunchAction task={task} projectId={task.project_id} />}
          {task.parent_id && <Button type="button" variant="ghost" onClick={() => onOpenTask(task.parent_id!)}>{t.taskManage.backToParent}</Button>}
        </div>
        <TaskWarnings notice={warningNotice} onDismiss={onDismissWarnings} />
        {!editing && <TaskWriteFeedback error={complete.error} onOpenTask={onOpenTask} pending={complete.isPending} onAcceptRevision={finish} />}
        {editing ? <TaskEditor key={task.id} task={task} onOpenTask={onOpenTask} onWritten={onWritten} onDone={() => setEditing(false)} /> : <>
        {task.waiting_on && <p className="text-sm font-medium text-destructive-ink">{task.waiting_on.kind === 'user' ? t.taskManage.waitingUser : t.taskManage.agent}: {task.waiting_on.reason}</p>}
        {task.executor_stopped && task.status !== 'completed' && <p className="text-sm text-warning-ink">{t.taskManage.stopped}</p>}
        {task.status_note && <p className="text-sm whitespace-pre-wrap break-words">{task.status_note}</p>}
        {!!task.management_hints?.length && <ul className="space-y-1 text-xs text-muted-foreground">{task.management_hints.map((hint) => <li key={hint}>{hint}</li>)}</ul>}

        <dl className="d-facts">
          {facts.map(([label, value]) => <div key={label}><dt>{label.replace(/[:：]$/, '')}</dt><dd>{value}</dd></div>)}
        </dl>
        {task.tags?.length > 0 && (
          <div className="flex items-center gap-1.5 flex-wrap">
            {task.tags.map((tag) => <span key={tag} className="d-tag bg-muted text-muted-foreground">{tag}</span>)}
          </div>
        )}

        {children.isLoading && <p role="status" className="text-xs text-muted-foreground">{t.common.loading}</p>}
        {children.error && <p role="alert" className="text-sm text-destructive-ink">{t.common.loadFailed(children.error.message)}</p>}
        {(subtasks.length > 0 || (task.subtask_progress?.total ?? 0) > 0) && (
          <section className="d-block" aria-label={t.taskManage.progress}>
            <h3>{t.taskManage.progress}{task.subtask_progress && <span className="num"> {task.subtask_progress.completed}/{task.subtask_progress.total}</span>}</h3>
            <div className="d-rows">
              {subtasks.map((child) => (
                <button key={child.id} type="button" className="d-row" onClick={() => onOpenTask(child.id)}>
                  <span className="d-what"><strong>{child.title}</strong></span>
                  <span className={cn('d-tag', statusConfig(child.status, t).className)}>{statusConfig(child.status, t).label}</span>
                </button>
              ))}
            </div>
          </section>
        )}

        {task.description && (
          <section className="d-block min-w-0">
            <h3>{t.taskDetail.sectionDesc}</h3>
            <p className="text-sm whitespace-pre-wrap break-words">{task.description}</p>
          </section>
        )}

        {task.result && (
          <section className="d-block min-w-0">
            <h3>{t.taskDetail.sectionResult}</h3>
            <pre className="text-xs bg-muted rounded-md p-3 overflow-y-auto max-h-48 whitespace-pre-wrap break-words">{task.result}</pre>
          </section>
        )}

        {memos.length > 0 && (
          <section className="d-block min-w-0">
            <h3>{t.taskDetail.sectionMemo}<span className="num"> {memos.length}</span></h3>
            <div className="space-y-2 max-h-64 overflow-y-auto">
              {memos.map((m, i) => {
                const style = MEMO_TYPE_STYLE[m.type] ?? MEMO_TYPE_STYLE.progress;
                // Meta (time / type / author) sits on its own line at every
                // width - sharing the row squeezed the body to a sliver next
                // to a long author name (user-reported).
                return (
                  <div key={i} className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-sm min-w-0">
                    <span className="text-muted-foreground shrink-0 text-xs num">{formatTime(m.timestamp, { hour: '2-digit', minute: '2-digit' })}</span>
                    <span className={cn('d-tag shrink-0', style.className)}>{style.label}</span>
                    <span className="text-muted-foreground shrink-0 text-xs">{m.author}</span>
                    <span className="min-w-0 basis-full break-words whitespace-pre-wrap">{m.content}</span>
                  </div>
                );
              })}
            </div>
          </section>
        )}

        <dl className="d-facts times">
          {([[t.taskDetail.timelineCreated, task.created_at], [t.taskDetail.timelineStarted, task.started_at], [t.taskDetail.timelineCompleted, task.completed_at]] as const)
            .filter(([, time]) => time)
            .map(([label, time]) => <div key={label}><dt>{label}</dt><dd className="num">{formatDateTime(time)}</dd></div>)}
        </dl>
        </>}
      </DialogContent>
    </Dialog>
  );
}
