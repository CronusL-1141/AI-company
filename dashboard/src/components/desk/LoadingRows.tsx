import { Skeleton } from '@/components/ui/skeleton';
import { cn } from '@/lib/utils';

/** Placeholder rows while a list loads, each as tall as the list's own rows. */
export function LoadingRows({ count = 3, height = 'h-12' }: { count?: number; height?: string }) {
  return <div className="d-rows">{Array.from({ length: count }, (_, n) => <Skeleton key={n} className={cn(height, 'w-full')} />)}</div>;
}
