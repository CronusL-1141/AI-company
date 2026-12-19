import { bucketBox, intensityLevel } from '@/lib/laneGeometry';
import { cn } from '@/lib/utils';

const LEVEL_OPACITY = ['opacity-0', 'opacity-35', 'opacity-65', 'opacity-100'] as const;

/** A history row's activity over the session, first to last activity (sparse [bucket, calls]). */
export function MiniActivityStrip({ strip, buckets, className }: {
  strip: [number, number][];
  buckets: number;
  className?: string;
}) {
  const max = Math.max(1, ...strip.map(([, calls]) => calls));
  return (
    <div className={cn('relative h-3 w-24 shrink-0 rounded-sm bg-muted/50', className)} aria-hidden="true">
      {strip.map(([index, calls]) => {
        const box = bucketBox(index, buckets);
        return (
          <div key={index} className={cn('absolute inset-y-0 bg-muted-foreground', LEVEL_OPACITY[intensityLevel(calls, max)])}
            style={{ left: `${box.left}%`, width: `${box.width}%` }} />
        );
      })}
    </div>
  );
}
