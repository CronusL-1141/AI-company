import { useT } from '@/i18n';
import { cn } from '@/lib/utils';

/** How many of the three bars each priority lights; critical is a tag, not bars. */
const LIT: Record<string, number> = { high: 3, medium: 2, low: 1 };

/**
 * A task's priority, told by shape so it never reads as a status: critical is a solid danger tag
 * with "!", high, medium and low light three, two or one signal bars in the level's colour,
 * then the word in grey. Every view that shows a priority uses this (colours in desk.css).
 */
export function PriorityTag({ priority }: { priority: string }) {
  const t = useT();
  const words: Record<string, string> = {
    critical: t.taskCard.priorityCritical,
    high: t.taskCard.priorityHigh,
    medium: t.taskCard.priorityMedium,
    low: t.taskCard.priorityLow,
  };
  const word = words[priority] ?? priority;
  if (priority === 'critical') {
    return <span className="d-tag d-prio critical"><span aria-hidden="true">!</span>{word}</span>;
  }
  const lit = LIT[priority] ?? 0;
  return (
    <span className={cn('d-tag d-prio', priority)}>
      {lit > 0 && (
        <svg width="13" height="10" viewBox="0 0 13 10" aria-hidden="true">
          {[1, 2, 3].map((bar) => (
            <rect key={bar} x={bar * 4 - 3} y={9 - bar * 3} width="3" height={bar * 3} rx="1" className={bar <= lit ? 'on' : undefined} />
          ))}
        </svg>
      )}
      {word}
    </span>
  );
}
