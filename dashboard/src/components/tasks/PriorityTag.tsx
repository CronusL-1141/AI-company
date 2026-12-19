import { LevelTag, type Level } from '@/components/shared/LevelTag';
import { useT } from '@/i18n';

/** A task's priority is the level of the same name. */
const LEVEL: Record<string, Level> = { critical: 'critical', high: 'high', medium: 'medium', low: 'low' };

/** A task's priority, in the words of the page's language. Every view that shows a priority uses this. */
export function PriorityTag({ priority }: { priority: string }) {
  const t = useT();
  const words: Record<string, string> = {
    critical: t.taskCard.priorityCritical,
    high: t.taskCard.priorityHigh,
    medium: t.taskCard.priorityMedium,
    low: t.taskCard.priorityLow,
  };
  return <LevelTag level={LEVEL[priority]} word={words[priority] ?? priority} />;
}
