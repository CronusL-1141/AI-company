import { useEffect, useMemo, useRef, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { Plus, X } from 'lucide-react';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { Skeleton } from '@/components/ui/skeleton';
import { CompletedSection } from '@/components/tasks/CompletedSection';
import { KanbanColumn, type WallFilter } from '@/components/tasks/KanbanColumn';
import { NewTaskDialog } from '@/components/tasks/NewTaskDialog';
import { TaskDetailDialog } from '@/components/tasks/TaskDetailDialog';
import { TaskWarnings } from '@/components/tasks/TaskWarnings';
import { useTaskWriteWarnings } from '@/components/tasks/useTaskWriteWarnings';
import { WallSummary } from '@/components/tasks/WallSummary';
import { SHOW_DONE } from '@/components/tasks/wallAddress';
import { useToast } from '@/components/shared/useToast';
import { useProjects } from '@/api/projects';
import { useProjectTaskWall, useTask, type TaskWriteResponse } from '@/api/tasks';
import { useT } from '@/i18n';
import { withParam } from '@/lib/searchParams';
import type { Task } from '@/types';

const FILTERS: WallFilter[] = ['running', 'stale', 'blocked', 'pending'];
const HORIZONS = ['short', 'mid', 'long'] as const;

/**
 * A project's task wall. The first screen answers what is in progress, what is stuck and what
 * comes next; the three horizon columns below hold every open task, the finished ones fold at
 * the end. The project, the filter, the finished tasks shown and the open task live in the address.
 */
export function TasksPage() {
  const t = useT();
  const [search, setSearch] = useSearchParams();
  const { data: projectsData, isLoading: projectsLoading } = useProjects();
  const projects = projectsData?.data ?? [];
  const asked = search.get('project') ?? '';
  const activeProjectId = (asked && projects.some((p) => p.id === asked) ? asked : '') || projects[0]?.id || '';
  const only = search.get('only') as WallFilter | null;
  const filter: WallFilter = only && FILTERS.includes(only) ? only : 'all';
  const detailId = search.get('task');
  const set = (name: string, value: string) => setSearch(withParam(name, value), { replace: true });

  const { data: wallData, isLoading: wallLoading, error: wallError } = useProjectTaskWall(activeProjectId);
  // Rows arrive in wall order (pending by score, then running, blocked, failed).
  const wall = useMemo(() => ({
    short: wallData?.wall?.short ?? [],
    mid: wallData?.wall?.mid ?? [],
    long: wallData?.wall?.long ?? [],
  }), [wallData]);
  const rows = useMemo(() => HORIZONS.flatMap((horizon) => wall[horizon]), [wall]);
  const digest = wallData?.digest;
  const notLoaded = wallData?.not_shown?.pending ?? 0;

  // The detail dialog fetches the task in full (wall rows are cards without description or
  // result); an open task's card fills in meanwhile.
  const openRow = useMemo(() => (detailId
    ? rows.find((task) => task.id === detailId) ?? rows.flatMap((task) => task.subtasks ?? []).find((task) => task.id === detailId) ?? null
    : null), [detailId, rows]);
  const { data: fetchedTask, error: detailError } = useTask(detailId ?? '');
  const fetched = fetchedTask?.data?.id === detailId ? fetchedTask.data : null;
  const detailTask: Task | null = detailId ? (fetched ? { ...openRow, ...fetched } : openRow) : null;
  const openTask = (id: string | null) => set('task', id ?? '');

  const [newTaskOpen, setNewTaskOpen] = useState(false);
  const doneOpen = search.get('show') === SHOW_DONE;
  const setDoneOpen = (open: boolean) => set('show', open ? SHOW_DONE : '');
  const doneRef = useRef<HTMLDivElement>(null);
  const showDone = () => { setDoneOpen(true); doneRef.current?.scrollIntoView({ block: 'start', behavior: 'smooth' }); };
  // Arriving with the finished tasks asked for (a project's 7-day figure), the page goes to them once the wall is in.
  const arrivedForDone = useRef(doneOpen);
  useEffect(() => {
    if (!arrivedForDone.current || !digest) return;
    arrivedForDone.current = false;
    doneRef.current?.scrollIntoView({ block: 'start' });
  }, [digest]);
  const { showToast, toastNode } = useToast();
  const { warningNotice, recordWarnings, dismissWarnings } = useTaskWriteWarnings();
  // Every write on this page ends visibly: what the service said, or its warnings.
  const written = (response: TaskWriteResponse) => {
    recordWarnings(response);
    showToast(response.message || t.common.saved);
  };
  const filterLabel: Record<WallFilter, string> = {
    all: '', running: t.desk.figures.doing, stale: t.tasks.sectionStale, blocked: t.desk.figures.stuck, pending: t.desk.figures.todo,
  };
  const columnTitle = { short: t.tasks.horizonShort, mid: t.tasks.horizonMid, long: t.tasks.horizonLong };

  return (
    <div className="d-page">
      {toastNode}
      <TaskWarnings notice={warningNotice} onDismiss={dismissWarnings} />

      <div className="d-bar">
        {projectsLoading ? <Skeleton className="h-8 w-40" /> : (
          <Select value={activeProjectId} onValueChange={(value) => setSearch((previous) => {
            const next = withParam('project', value ?? '')(previous);
            next.delete('only');
            next.delete('task');
            return next;
          }, { replace: true })}>
            <SelectTrigger className="w-[240px] max-w-full" aria-label={t.tasks.selectProject}>
              <SelectValue placeholder={t.tasks.selectProject}>
                {projects.find((p) => p.id === activeProjectId)?.name ?? t.tasks.selectProject}
              </SelectValue>
            </SelectTrigger>
            <SelectContent>
              {projects.map((p) => <SelectItem key={p.id} value={p.id}>{p.name}</SelectItem>)}
            </SelectContent>
          </Select>
        )}
        {filter !== 'all' && (
          <button type="button" className="d-chip" onClick={() => set('only', '')} aria-label={t.tasks.clearFilter}>
            {t.tasks.filterOn(filterLabel[filter])}<X aria-hidden="true" />
          </button>
        )}
        <button type="button" className="d-btn solid end" disabled={!activeProjectId} onClick={() => setNewTaskOpen(true)}>
          <Plus className="d-ic" aria-hidden="true" />{t.tasks.createTask}
        </button>
      </div>

      {wallLoading ? (
        <div className="d-cols">{HORIZONS.map((horizon) => <Skeleton key={horizon} className="h-48" />)}</div>
      ) : wallError ? (
        <p role="alert" className="d-trouble inline">{t.tasks.loadFailed((wallError as Error).message)}</p>
      ) : !activeProjectId ? (
        <p className="d-none">{t.tasks.selectProjectHint}</p>
      ) : (
        <>
          {digest && (
            <WallSummary digest={digest} filter={filter} onFilter={(next) => set('only', next === 'all' ? '' : next)}
              onOpen={openTask} onShowDone={showDone} />
          )}
          <div className="d-cols">
            {HORIZONS.map((horizon) => (
              <KanbanColumn key={horizon} title={columnTitle[horizon]} tasks={wall[horizon]} filter={filter}
                staleDays={digest?.stale_days ?? 7} onOpenTask={openTask} />
            ))}
          </div>
          {notLoaded > 0 && <p className="d-none">{t.tasks.pendingNotLoaded(notLoaded)}</p>}
          {digest && (
            <div ref={doneRef}>
              <CompletedSection projectId={activeProjectId} total={digest.completed_total} lastWeek={digest.closed_7d}
                open={doneOpen} onOpenChange={setDoneOpen} onOpen={openTask} />
            </div>
          )}
        </>
      )}

      <TaskDetailDialog
        key={detailId}
        onWritten={written}
        warningNotice={warningNotice}
        onDismissWarnings={dismissWarnings}
        onOpenTask={openTask}
        ready={!!fetched}
        loadError={detailError}
        task={detailTask}
        open={!!detailTask}
        onOpenChange={(open) => { if (!open) openTask(null); }}
      />
      <NewTaskDialog key={activeProjectId} projectId={activeProjectId} open={newTaskOpen} onOpenChange={setNewTaskOpen}
        options={rows.flatMap((task) => [task, ...(task.subtasks ?? [])])} onCreated={written} />
    </div>
  );
}
