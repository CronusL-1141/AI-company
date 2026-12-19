import type { FigureKey } from '@/components/desk/Figures';
import type { WallFilter } from './KanbanColumn';

/** Which figure stands for a filter of the wall's columns; the finished figure opens the finished tasks instead. */
export const FILTER_OF: Partial<Record<FigureKey, WallFilter>> = { doing: 'running', stuck: 'blocked', todo: 'pending' };

/** The address value that opens the wall's finished tasks (`show=done`). */
export const SHOW_DONE = 'done';

/**
 * A project's task wall: the whole of it, or where one of its figures leads (that slice of the
 * columns, or its finished tasks open).
 */
export function wallHref(projectId: string, figure?: FigureKey): string {
  const params = new URLSearchParams({ project: projectId });
  if (figure) {
    const filter = FILTER_OF[figure];
    if (filter) params.set('only', filter);
    else params.set('show', SHOW_DONE);
  }
  return `/tasks?${params}`;
}

/** A project's task wall with one of its tasks open. */
export function taskHref(projectId: string, taskId: string): string {
  return `/tasks?${new URLSearchParams({ project: projectId, task: taskId })}`;
}
