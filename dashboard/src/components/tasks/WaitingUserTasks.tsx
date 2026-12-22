import { useState } from 'react';
import { useProjects } from '@/api/projects';
import { useTask, useWaitingUserTasks } from '@/api/tasks';
import { useT } from '@/i18n';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { cn } from '@/lib/utils';
import { TaskDetailDialog } from './TaskDetailDialog';
import { TaskWarnings } from './TaskWarnings';
import { useTaskWriteWarnings } from './useTaskWriteWarnings';

const ALL_PROJECTS = '__all__';

/**
 * Tasks waiting on the user's decision, every project by default or one project.
 * One server list decides what waits (the sidebar badge's predicate, the digest's
 * rows); this only picks the project and labels each row with its project.
 */
export function WaitingUserTasks() {
  const t = useT();
  const projects = useProjects();
  const [projectId, setProjectId] = useState(ALL_PROJECTS);
  const waiting = useWaitingUserTasks(projectId === ALL_PROJECTS ? '' : projectId);
  const [taskId, setTaskId] = useState('');
  const task = useTask(taskId);
  const { warningNotice, recordWarnings, dismissWarnings } = useTaskWriteWarnings();
  const names = new Map(projects.data?.data.map((p) => [p.id, p.name]));
  const projectLabel = (id: string | null | undefined) =>
    id ? names.get(id) ?? id.slice(0, 8) : t.taskManage.waitingNoProject;
  const items = waiting.data?.data ?? [];
  const error = projects.error || waiting.error;
  return <section className="d-panel" aria-label={t.taskManage.waitingTitle}>
    <div className="d-bar">
      <Select value={projectId} onValueChange={(value) => setProjectId(value ?? ALL_PROJECTS)}>
        <SelectTrigger size="sm" aria-label={t.tasks.selectProject}><SelectValue /></SelectTrigger>
        <SelectContent>
          <SelectItem value={ALL_PROJECTS}>{t.common.allProjects}</SelectItem>
          {projects.data?.data.map((p) => <SelectItem key={p.id} value={p.id}>{p.name}</SelectItem>)}
        </SelectContent>
      </Select>
    </div>
    <TaskWarnings notice={warningNotice} onDismiss={dismissWarnings} />
    {(projects.isLoading || waiting.isLoading) && <p className="d-none">{t.common.loading}</p>}
    {error && <p role="alert" className="d-trouble inline">{t.common.loadFailed(error.message)}</p>}
    {waiting.data && items.length === 0 && <p className="d-none">{t.taskManage.waitingEmpty}</p>}
    <div className={cn('d-rows', projectId === ALL_PROJECTS && 'led')}>
      {items.map((item) => <button key={item.id} type="button" onClick={() => setTaskId(item.id)} className="d-row">
        {projectId === ALL_PROJECTS && <span className="lead">{projectLabel(item.project_id)}</span>}
        <span className="d-what">
          <strong className="cut">{item.parent_title && <span className="sub">{item.parent_title} / </span>}{item.title}</strong>
          {item.waiting_on?.reason && <small className="cut" title={item.waiting_on.reason}>{item.waiting_on.reason}</small>}
        </span>
        <span className="d-tag warn">{t.taskManage.waitingUser}</span>
      </button>)}
    </div>
    {task.error && <p role="alert" className="d-trouble inline">{t.common.loadFailed(task.error.message)}</p>}
    <TaskDetailDialog onWritten={recordWarnings} warningNotice={warningNotice} onDismissWarnings={dismissWarnings} onOpenTask={setTaskId} key={taskId} task={task.data?.data ?? null} open={!!taskId && !!task.data?.data} onOpenChange={(open) => { if (!open) setTaskId(''); }} />
  </section>;
}
