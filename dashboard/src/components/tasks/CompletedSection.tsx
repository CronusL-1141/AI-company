import { useEffect, useMemo, useRef } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { Skeleton } from '@/components/ui/skeleton';
import { CheckCircle2 } from 'lucide-react';
import { completedTasksKey, useCompletedTasks } from '@/api/tasks';
import { useT } from '@/i18n';
import { cn } from '@/lib/utils';
import { formatDate, formatTime, parseServerTime } from '@/lib/datetime';
import { priorityConfig } from './TaskCard';
import type { CompletedTaskRow } from '@/types';
import { FoldToggle } from '@/components/desk/Fold';

/** Local calendar day of a completion, as a sortable key. */
function dayKey(row: CompletedTaskRow): string {
  const d = parseServerTime(row.completed_at ?? row.created_at);
  if (!d) return '';
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}

/**
 * Completed tasks, folded by default: the header counts come from the digest, and short rows load
 * 50 at a time only once the section is opened (the full rows of every completed task made the
 * page's first load 1.48 MB). The page opens it too, from the figure of tasks done.
 */
export function CompletedSection({ projectId, total, lastWeek, open, onOpenChange, onOpen }: {
  projectId: string;
  total: number;
  lastWeek: number;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onOpen: (id: string) => void;
}) {
  const t = useT();
  const query = useCompletedTasks(projectId, open);
  // Task events refetch the wall only; the list follows when its count moves.
  const queryClient = useQueryClient();
  const seenTotal = useRef(total);
  useEffect(() => {
    if (seenTotal.current === total) return;
    seenTotal.current = total;
    void queryClient.invalidateQueries({ queryKey: completedTasksKey(projectId) });
  }, [total, projectId, queryClient]);
  const rows = useMemo(() => query.data?.pages.flatMap((page) => page.completed) ?? [], [query.data]);
  const days = useMemo(() => {
    const groups = new Map<string, CompletedTaskRow[]>();
    for (const row of rows) {
      const key = dayKey(row);
      groups.set(key, [...(groups.get(key) ?? []), row]);
    }
    return [...groups.entries()];
  }, [rows]);

  return (
    <section id="done" className="d-done" aria-label={t.tasks.completedHeader(total, lastWeek)}>
      <FoldToggle open={open} onToggle={() => onOpenChange(!open)}>
        <CheckCircle2 className="ok" aria-hidden="true" />
        <span className="num">{t.tasks.completedHeader(total, lastWeek)}</span>
      </FoldToggle>
      {open && (
        <div className="d-done-days">
          {query.isLoading && <Skeleton className="h-24" />}
          {!query.isLoading && rows.length === 0 && <p className="d-none">{t.tasks.completedEmpty}</p>}
          {days.map(([day, dayRows]) => (
            <div key={day}>
              <h4 className="num">
                {formatDate(dayRows[0].completed_at ?? dayRows[0].created_at, { month: '2-digit', day: '2-digit', weekday: 'short' })}
                {' · '}{dayRows.length}
              </h4>
              <div className="d-rows grid">
                {dayRows.map((row) => {
                  const priority = priorityConfig(row.priority, t);
                  return (
                    <button key={row.id} type="button" className="d-row" onClick={() => onOpen(row.id)}
                      title={row.parent_id ? `${row.parent_title || row.parent_id} / ${row.title}` : row.title}>
                      <span className="lead num">{formatTime(row.completed_at, { hour: '2-digit', minute: '2-digit', hour12: false })}</span>
                      <span className="d-what">
                        <strong className="cut">{row.title}</strong>
                        {row.parent_id && <small className="cut">{row.parent_title || row.parent_id}</small>}
                      </span>
                      <span className={cn('d-tag', priority.className)}>{priority.label}</span>
                    </button>
                  );
                })}
              </div>
            </div>
          ))}
          {query.hasNextPage && (
            <button type="button" className="d-btn" disabled={query.isFetchingNextPage} onClick={() => void query.fetchNextPage()}>
              {t.tasks.completedLoadMore}
            </button>
          )}
        </div>
      )}
    </section>
  );
}
