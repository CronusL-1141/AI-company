import type { FigureKey } from '@/components/desk/Figures';
import type { WallFilter } from './KanbanColumn';

/** Which figure stands for a filter of the wall's columns; the finished figure opens the finished tasks instead. */
export const FILTER_OF: Partial<Record<FigureKey, WallFilter>> = { doing: 'running', stuck: 'blocked', todo: 'pending' };

/** The address value that opens the wall's finished tasks (`show=done`). */
export const SHOW_DONE = 'done';

/** Where one of a project's figures leads on the task wall: that slice of the columns, or its finished tasks open. */
export function wallHref(projectId: string, figure: FigureKey): string {
  const params = new URLSearchParams({ project: projectId });
  const filter = FILTER_OF[figure];
  if (filter) params.set('only', filter);
  else params.set('show', SHOW_DONE);
  return `/tasks?${params}`;
}
