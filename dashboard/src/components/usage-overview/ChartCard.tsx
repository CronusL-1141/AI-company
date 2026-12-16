import type { ReactNode } from 'react';
import { Card, CardContent } from '@/components/ui/card';

/** A chart with its title and, at the right, what it shows or the control that changes it. */
export function ChartCard({ title, aside, children }: { title: string; aside?: ReactNode; children: ReactNode }) {
  return (
    <Card>
      <CardContent className="space-y-3">
        <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
          <h2 className="text-base font-medium">{title}</h2>
          <div className="text-xs text-muted-foreground tabular-nums">{aside}</div>
        </div>
        {children}
      </CardContent>
    </Card>
  );
}
