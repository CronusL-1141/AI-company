import { cn } from '@/lib/utils';

/** How pressing something is, one scale for every view: a task's priority, a decision's urgency. */
export type Level = 'critical' | 'high' | 'medium' | 'low';

/** How many of the three bars each level lights; critical is a tag, not bars. */
const LIT: Record<Level, number> = { critical: 0, high: 3, medium: 2, low: 1 };

/**
 * A level told by shape, so it never reads as a status: critical is a solid danger tag with "!";
 * high, medium and low light three, two or one signal bars in the level's colour, then the word
 * in grey. A level it does not know shows the word alone. Colours in desk.css (.d-level).
 */
export function LevelTag({ level, word }: { level: Level | undefined; word: string }) {
  if (level === 'critical') {
    return <span className="d-tag d-level critical"><span aria-hidden="true">!</span>{word}</span>;
  }
  const lit = level ? LIT[level] : 0;
  return (
    <span className={cn('d-tag d-level', level)}>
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
