import { useState } from 'react';
import { TaskCard } from './TaskCard';
import { useT } from '@/i18n';
import type { Task } from '@/types';
import { FoldToggle } from '@/components/desk/Fold';

/** Which slice of the wall the figures asked for ("all" = no filter). */
export type WallFilter = 'all' | 'running' | 'stale' | 'blocked' | 'pending';

// Pending cards shown before the fold: the rest of the backlog is one click away.
const PENDING_VISIBLE = 8;

interface KanbanColumnProps {
  title: string;
  /** The column's open tasks in wall order: pending by score, then the rest. */
  tasks: Task[];
  filter: WallFilter;
  staleDays: number;
  onOpenTask: (id: string) => void;
}

function Section({ title, count, children }: { title: string; count: number; children: React.ReactNode }) {
  return (
    <section className="d-sec" aria-label={title}>
      <h4>{title}<span className="num">{count}</span></h4>
      {children}
    </section>
  );
}

/**
 * One horizon column, sectioned: in progress (latest activity first, stale ones folded
 * into a count), stuck, failed, then to do by score with the tail folded.
 * Every open task is either a card or inside a fold's count. Stuck is blocked only, as the
 * figure that filters for it counts; the failed are their own section, in the whole wall only.
 */
export function KanbanColumn({ title, tasks, filter, staleDays, onOpenTask }: KanbanColumnProps) {
  const t = useT();
  const [staleOpen, setStaleOpen] = useState(false);
  const [pendingOpen, setPendingOpen] = useState(false);

  const byActivity = (a: Task, b: Task) => (b.last_activity_at ?? '').localeCompare(a.last_activity_at ?? '');
  const active = tasks.filter((task) => task.status === 'running' && !task.stale).sort(byActivity);
  const stale = tasks.filter((task) => task.status === 'running' && task.stale)
    .sort((a, b) => (b.idle_days ?? 0) - (a.idle_days ?? 0));
  const stuck = tasks.filter((task) => task.status === 'blocked');
  const failed = tasks.filter((task) => task.status === 'failed');
  const pending = tasks.filter((task) => task.status === 'pending');

  const show = (slice: WallFilter) => filter === 'all' || filter === slice;
  const showRunning = show('running') || filter === 'stale';
  const staleShown = staleOpen || filter === 'running' || filter === 'stale';
  const pendingShown = pendingOpen || filter === 'pending' ? pending : pending.slice(0, PENDING_VISIBLE);
  const card = (task: Task) => <TaskCard key={task.id} task={task} staleDays={staleDays} onOpenTask={onOpenTask} />;

  const sections: React.ReactNode[] = [];
  if (showRunning && (active.length || stale.length)) {
    sections.push(
      <Section key="running" title={t.tasks.sectionRunning} count={active.length + stale.length}>
        {filter !== 'stale' && active.map(card)}
        {stale.length > 0 && filter !== 'stale' && filter !== 'running' && (
          <FoldToggle open={staleOpen} onToggle={() => setStaleOpen(!staleOpen)} warn>
            {staleOpen ? t.tasks.showLess : t.tasks.staleFolded(stale.length)}
          </FoldToggle>
        )}
        {staleShown && stale.map(card)}
      </Section>,
    );
  }
  if (show('blocked') && stuck.length) {
    sections.push(<Section key="blocked" title={t.tasks.sectionBlocked} count={stuck.length}>{stuck.map(card)}</Section>);
  }
  if (filter === 'all' && failed.length) {
    sections.push(<Section key="failed" title={t.tasks.sectionFailed} count={failed.length}>{failed.map(card)}</Section>);
  }
  if (show('pending') && pending.length) {
    sections.push(
      <Section key="pending" title={t.tasks.sectionPending} count={pending.length}>
        {pendingShown.map(card)}
        {pending.length > PENDING_VISIBLE && filter !== 'pending' && (
          <FoldToggle open={pendingOpen} onToggle={() => setPendingOpen(!pendingOpen)}>
            {pendingOpen ? t.tasks.showLess : t.tasks.pendingFolded(pending.length - PENDING_VISIBLE)}
          </FoldToggle>
        )}
      </Section>,
    );
  }

  return (
    <section className="d-col" aria-label={title}>
      <h3 className="d-head">{title}<i className="num">{tasks.length}</i></h3>
      {sections.length ? sections : <p className="d-none">{t.tasks.noTasks}</p>}
    </section>
  );
}
