import type { ReactNode } from 'react';
import type { UsageSeries } from '@/api/usageSeries';
import { useT } from '@/i18n';
import { hostName, offsetName } from './seriesView';

/** `MM-DD`, or the whole date once it is another year's. */
function shortDay(day: string, today: string): string {
  return day.slice(0, 4) === today.slice(0, 4) ? day.slice(5) : day;
}

/** Since when each host's usage is in the numbers, and whose clock draws the days; `children`: what else to know first. */
export function CoverageStrip({ series, children }: { series: UsageSeries; children?: ReactNode }) {
  const all = useT();
  const t = all.usageOverview;
  const today = series.buckets[series.buckets.length - 1].start;
  const hosts = Object.entries(series.coverage).sort(([, a], [, b]) => a.measured_from.localeCompare(b.measured_from));
  const otherClock = -new Date().getTimezoneOffset() !== series.utc_offset_minutes;
  return (
    <div className="space-y-1 rounded-lg border border-amber-400/70 bg-amber-50 px-3 py-2 text-xs text-amber-900 dark:border-amber-700/70 dark:bg-amber-950/40 dark:text-amber-200">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
        <span className="font-semibold">{t.coverageTitle}</span>
        {hosts.map(([harness, host]) => {
          const name = hostName(all, harness);
          const from = shortDay(host.measured_from, today);
          return (
            <span key={harness} title={host.backfilled_until ? t.coverageBackfilled(host.backfilled_until) : undefined}>
              {host.complete_from > host.measured_from
                ? t.coveragePartly(name, from, shortDay(host.complete_from, today))
                : t.coverageSince(name, from)}
            </span>
          );
        })}
        {otherClock && <span>{t.otherClock(offsetName(series.utc_offset_minutes))}</span>}
      </div>
      {children}
    </div>
  );
}
