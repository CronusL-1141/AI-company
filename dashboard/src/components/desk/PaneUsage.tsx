import { useState, type ReactNode } from 'react';
import { Link } from 'react-router-dom';
import { useUsageImports } from '@/api/usageTransfer';
import { useUsageSeries, YEAR_BY_DAY } from '@/api/usageSeries';
import { amountMeasure } from '@/components/usage-overview/amountMeasure';
import { LoadFailed } from '@/components/usage-overview/LoadFailed';
import { ProviderSwitch } from '@/components/usage-overview/ProviderSwitch';
import { SeriesLegend } from '@/components/usage-overview/SeriesLegend';
import { shownGroups } from '@/components/usage-overview/seriesView';
import { SummaryTiles } from '@/components/usage-overview/SummaryTiles';
import { YearCard } from '@/components/usage-overview/YearCard';
import { Skeleton } from '@/components/ui/skeleton';
import { useT } from '@/i18n';
import { useHarnessChoice } from '@/lib/harnessChoice';
import { importedProjectNames } from '@/lib/usageProjects';
import { useReadAgainWhenBack } from './useDeskOverview';

/**
 * A project's usage in its pane: the last 30 days, the year by day, and the models it went to
 * (picking one shades the year by it alone). The usage page has the rest. Read on opening, as there;
 * having no refresh button, a read that failed is asked again when the desk is back in touch.
 */
export function PaneUsage({ projectId }: { projectId: string }) {
  const t = useT();
  const { data: imports } = useUsageImports();
  const [harness] = useHarnessChoice();
  const [only, setOnly] = useState<string | null>(null);
  const year = useUsageSeries(YEAR_BY_DAY, 'model', { project: projectId, harness });
  useReadAgainWhenBack(year);

  let body: ReactNode;
  if (year.error) body = <LoadFailed error={year.error} />;
  else if (!year.data) body = <Skeleton className="h-40 w-full" />;
  else {
    const amounts = amountMeasure(t, [year.data.amounts]);
    const groups = shownGroups(year.data.usage, t, importedProjectNames(imports ?? [], t.usageOverview.transfer));
    const picked = groups.find(({ key }) => key === only) ?? null;
    body = (
      <>
        <SummaryTiles name={t.usageOverview.rangeNames['30d']} steps={year.data.usage.buckets.slice(-30)} year={year.data.usage} amounts={amounts} />
        <YearCard series={year.data.usage} measure={amounts} amounts={amounts} only={picked} />
        {groups.length > 0 && <SeriesLegend groups={groups} only={picked?.key ?? null} onOnly={setOnly} />}
      </>
    );
  }
  return (
    <section className="d-pusage" aria-label={t.desk.usage}>
      <div className="d-phead">
        <h3>{t.desk.usage}</h3>
        <ProviderSwitch />
        <Link className="to" to={`/usage/overview?${new URLSearchParams({ project: projectId })}`}>{t.desk.seeAll}</Link>
      </div>
      {body}
    </section>
  );
}
