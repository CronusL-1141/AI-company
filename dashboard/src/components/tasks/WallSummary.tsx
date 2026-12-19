import { useState } from 'react';
import { Figures, type FigureKey } from '@/components/desk/Figures';
import { RelativeTime } from '@/components/shared/RelativeTime';
import { useT } from '@/i18n';
import { cn } from '@/lib/utils';
import type { DigestItem, TaskWallDigest } from '@/types';
import type { WallFilter } from './KanbanColumn';
import { activityLabel, priorityConfig, statusConfig } from './TaskCard';
import { FoldToggle } from '@/components/desk/Fold';

const ROWS = 5;

/** Which figure stands for a filter of the wall, and back. */
const FILTER_OF: Partial<Record<FigureKey, WallFilter>> = { doing: 'running', stuck: 'blocked', todo: 'pending' };
const FIGURE_OF: Partial<Record<WallFilter, FigureKey>> = { running: 'doing', blocked: 'stuck', pending: 'todo' };

const days = (n: number | null | undefined) => Math.floor(n ?? 0);

function Row({ item, onOpen, lead, trail }: {
  item: DigestItem; onOpen: (id: string) => void; lead?: React.ReactNode; trail?: React.ReactNode;
}) {
  return (
    <button type="button" className="d-row" onClick={() => onOpen(item.id)}
      title={item.parent_title ? `${item.parent_title} / ${item.title}` : item.title}>
      {lead}
      <span className="d-what">
        <strong className="cut">{item.title}</strong>
        {item.parent_title && <small className="cut">{item.parent_title}</small>}
      </span>
      {trail}
    </button>
  );
}

function List({ title, count, empty, children }: { title: string; count?: number; empty: string | false; children: React.ReactNode }) {
  return (
    <section className="d-block" aria-label={title}>
      <h3>{title}{count ? <span className="num"> {count}</span> : null}</h3>
      <div className="d-rows">{empty ? <p className="d-none">{empty}</p> : children}</div>
    </section>
  );
}

/**
 * The first screen of the wall: where the project's tasks stand (the overview's four figures, each a
 * filter of the columns below), the few numbers that need a look, and three short lists: what moved
 * last, what is stuck, what comes next. All of it from the one digest the wall answer carries.
 */
export function WallSummary({ digest, filter, onFilter, onOpen, onShowDone }: {
  digest: TaskWallDigest;
  filter: WallFilter;
  onFilter: (filter: WallFilter) => void;
  onOpen: (id: string) => void;
  onShowDone: () => void;
}) {
  const t = useT();
  const [stuckOpen, setStuckOpen] = useState(false);
  const counts = {
    done: digest.closed_7d,
    doing: digest.by_status.running ?? 0,
    stuck: digest.by_status.blocked ?? 0,
    todo: digest.by_status.pending ?? 0,
  };
  const failed = digest.by_status.failed ?? 0;
  const pick = (key: FigureKey) => {
    if (key === 'done') { onShowDone(); return; }
    const next = FILTER_OF[key]!;
    onFilter(filter === next ? 'all' : next);
  };
  const toggle = (next: WallFilter) => onFilter(filter === next ? 'all' : next);
  // What waits on the user is a kind of stuck: it sits in that list, first, tagged.
  const waiting = digest.waiting_user ?? [];
  const waitingIds = new Set(waiting.map((item) => item.id));
  const stuck = [...waiting, ...digest.stuck.filter((item) => !waitingIds.has(item.id))];
  const stuckShown = stuckOpen ? stuck : stuck.slice(0, ROWS);

  return (
    <section className="d-panel" aria-label={t.tasks.statsLabel}>
      <Figures counts={counts} onPick={pick} picked={FIGURE_OF[filter] ?? null} />
      <p className="d-meta num">
        <span>{t.tasks.metaOpen(digest.open_total)}</span>
        <button type="button" className={cn('to', digest.stale_running > 0 && 'warn')} aria-pressed={filter === 'stale'}
          title={t.tasks.staleDefinition(digest.stale_days)} onClick={() => toggle('stale')}>
          {t.tasks.metaStale(digest.stale_running)}
        </button>
        {failed > 0 && <span className="bad">{t.tasks.metaFailed(failed)}</span>}
        {digest.blocked_oldest_days != null && <span>{t.tasks.metaBlockedOldest(days(digest.blocked_oldest_days))}</span>}
        {digest.dormant_pending > 0 && <span>{t.tasks.metaDormant(digest.dormant_pending, digest.dormant_days)}</span>}
        <span>{t.tasks.metaCreated(digest.created_7d)}</span>
      </p>
      <div className="d-sides three">
        <List title={t.tasks.overviewRecent} empty={digest.recent.length === 0 && t.tasks.overviewRecentEmpty}>
          {digest.recent.map((item) => {
            const status = statusConfig(item.status, t);
            return (
              <Row key={item.id} item={item} onOpen={onOpen}
                lead={<span className="lead num"><RelativeTime date={item.activity_at} /> · {activityLabel(item.activity_kind, item.activity_memo_type, t)}</span>}
                trail={<span className={cn('d-tag', status.className)}>{status.label}</span>} />
            );
          })}
        </List>
        <List title={t.tasks.overviewStuck} count={stuck.length} empty={stuck.length === 0 && t.tasks.overviewStuckEmpty}>
          {stuckShown.map((item) => (
            <Row key={item.id} item={item} onOpen={onOpen}
              trail={waitingIds.has(item.id)
                ? <span className="d-tag warn">{t.taskManage.waitingUser}</span>
                : <span className={cn('d-tag num', item.status === 'running' ? 'warn' : 'bad')}>
                  {item.status === 'blocked' ? t.tasks.blockedDays(days(item.blocked_days))
                    : item.status === 'running' ? t.tasks.staleDays(days(item.idle_days))
                      : statusConfig(item.status, t).label}
                </span>} />
          ))}
          {stuck.length > ROWS && (
            <FoldToggle open={stuckOpen} onToggle={() => setStuckOpen(!stuckOpen)}>
              {stuckOpen ? t.tasks.showLess : t.tasks.showMore(stuck.length - ROWS)}
            </FoldToggle>
          )}
        </List>
        <List title={t.desk.next} empty={digest.top.length === 0 && t.tasks.overviewTopEmpty}>
          {digest.top.map((item) => {
            const priority = priorityConfig(item.priority, t);
            return (
              <Row key={item.id} item={item} onOpen={onOpen}
                lead={<span className={cn('d-tag', priority.className)}>{priority.label}</span>}
                trail={<span className="lead num end">{t.tasks.wallDays(days(item.wall_days))}</span>} />
            );
          })}
        </List>
      </div>
    </section>
  );
}
