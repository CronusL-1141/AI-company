import { useState, type ReactNode } from 'react';
import { RefreshCw } from 'lucide-react';
import { useQueryClient } from '@tanstack/react-query';
import { useSyncNodes } from '@/api/sync';
import { useUsageImports } from '@/api/usageTransfer';
import { LAYER_KEYS, seriesQueries, useUsageSeries, type LayerKey, type SeriesSplit } from '@/api/usageSeries';
import { SegmentedControl, type SegmentedOption } from '@/components/shared/SegmentedControl';
import { Button } from '@/components/ui/button';
import { Skeleton } from '@/components/ui/skeleton';
import { useT, type Translations } from '@/i18n';
import { hasUsageDeviceFilter, usageDeviceScope } from '@/lib/usageDevices';
import { importedProjectNames } from '@/lib/usageProjects';
import { cn } from '@/lib/utils';
import { useNodeFilter } from '@/stores/nodeFilter';
import { CoverageStrip } from './CoverageStrip';
import { layerName, messagesMeasure, tokensMeasure } from './measures';
import { amountMeasure } from './amountMeasure';
import { AmountNotes, currentCatalogNote } from './AmountNotes';
import { RecentCards } from './RecentCards';
import { SeriesLegend } from './SeriesLegend';
import { shownGroups } from './seriesView';
import { SummaryTiles } from './SummaryTiles';
import { YearCard } from './YearCard';

/**
 * Usage over time: the overview page and a project's usage tab
 * (docs/usage-overview-design.md section 3). `project` is whose usage: '' for all of it,
 * `unassigned` for what no project owns. The machine comes from the header's filter.
 * Usage adds up by date; a plan limit that resets changes nothing here.
 *
 * Two answers draw everything, split the same way: the year by day, whose end is also
 * the last 30 and 7 days, and the last day by hour. Each brings the usage and what it
 * costs. The coverage strip above them says since when each host's usage is in the
 * numbers, and what has no amount.
 */
export function UsageOverview({ project, heading, controls, beforeCharts, afterCharts }: {
  project: string;
  heading: ReactNode;
  controls?: ReactNode;
  beforeCharts?: ReactNode;
  afterCharts?: ReactNode;
}) {
  const t = useT();
  const text = t.usageOverview;
  const client = useQueryClient();
  const { data: nodes } = useSyncNodes();
  const { data: imports } = useUsageImports();
  const node = useNodeFilter((state) => state.node);
  const usageNode = useNodeFilter((state) => state.usageNode);
  const computers = imports ?? [];
  const [measureId, setMeasureId] = useState('amount');
  const [layer, setLayer] = useState<LayerKey>('output_tokens');
  const [wantedSplit, setWantedSplit] = useState<SeriesSplit>('model');
  const [wantedOnly, setWantedOnly] = useState<string | null>(null);

  const splits = splitOptions(project === '', hasUsageDeviceFilter(nodes, computers), text);
  const split = splits.some(({ value }) => value === wantedSplit) ? wantedSplit : 'model';

  const scope = { project, node: usageDeviceScope(node, usageNode, imports) };
  const year = useUsageSeries('day', 365, split, scope);
  const day = useUsageSeries('hour', 24, split, scope);
  const error = year.error ?? day.error;

  const amounts = amountMeasure(t, [year.data, day.data].flatMap((answer) => answer?.amounts ?? []));
  const measures = [amounts, tokensMeasure(t, layer), messagesMeasure(t)];
  const measure = measures.find(({ id }) => id === measureId) ?? amounts;

  let body: ReactNode;
  if (error) {
    body = (
      <p role="alert" className="rounded border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm text-destructive">
        {t.common.loadFailed(error.message)}
      </p>
    );
  } else if (!year.data || !day.data) {
    body = (
      <div className="space-y-3" role="status" aria-label={t.common.loading}>
        {['h-24', 'h-52', 'h-64'].map((height) => <Skeleton key={height} className={cn('w-full', height)} />)}
      </div>
    );
  } else {
    const { usage, amounts: yearlyAmounts } = year.data;
    const showsProjects = usage.group_by === 'project' || day.data.usage.group_by === 'project';
    const projectNames = showsProjects ? importedProjectNames(computers, text.transfer) : undefined;
    const groups = shownGroups(usage, t, nodes, projectNames);
    const only = groups.find(({ key }) => key === wantedOnly) ?? null;
    const withoutNumber = new Set(groups.filter(({ key }) => measure.read(usage.buckets, key)?.amount === null).map(({ key }) => key));
    const pending = year.isPlaceholderData || day.isPlaceholderData;
    body = (
      <div className={cn('space-y-3 transition-opacity', pending && 'opacity-60')} aria-busy={pending}>
        {usage.last_used_at !== null && (
          <CoverageStrip series={usage}><AmountNotes amounts={yearlyAmounts} nodes={nodes} imports={computers} /></CoverageStrip>
        )}
        <SummaryTiles series={usage} amounts={amounts} catalogNote={currentCatalogNote(t, yearlyAmounts)} />
        <YearCard series={usage} measure={measure} only={only} />
        {groups.length > 0 && (
          <SeriesLegend groups={groups} withoutNumber={withoutNumber} only={only?.key ?? null} onOnly={setWantedOnly} />
        )}
        <RecentCards
          year={{ series: usage, groups }}
          day={{ series: day.data.usage, groups: shownGroups(day.data.usage, t, nodes, projectNames) }}
          measure={measure} only={only} scope={scope}
          splitControl={splits.length > 1 && (
            <SegmentedControl small label={text.splitLabel} options={splits} value={split} onChange={setWantedSplit} />
          )} />
      </div>
    );
  }

  return (
    <div className="mx-auto max-w-[1180px] space-y-3">
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div>{heading}</div>
        <div className="flex flex-wrap items-center gap-2">
          {controls}
          <SegmentedControl label={text.measureLabel} value={measure.id} onChange={setMeasureId}
            options={measures.map(({ id, label }) => ({ value: id, label }))} />
          {measure.id === 'tokens' && (
            <SegmentedControl small label={text.layerLabel} value={layer} onChange={setLayer}
              options={LAYER_KEYS.map((key) => ({ value: key, label: layerName(t, key) }))} />
          )}
          <Button variant="outline" size="sm" aria-label={text.refresh} title={text.refresh}
            onClick={() => void client.invalidateQueries(seriesQueries)}>
            <RefreshCw className="h-3.5 w-3.5" aria-hidden />
          </Button>
        </div>
      </header>
      {beforeCharts}
      {measure.id === 'tokens' && layer === 'cache_creation_tokens' && (
        <p className="text-xs text-muted-foreground">{text.codexCacheWrite}: {t.usage.layerUnverifiedHint}</p>
      )}
      {body}
      {afterCharts}
      <p className="text-[11px] leading-relaxed text-muted-foreground">{text.footnote}</p>
    </div>
  );
}

/** The splits that say something here: one project has no split by project, one machine none by device. */
function splitOptions(everyProject: boolean, severalMachines: boolean, text: Translations['usageOverview']): SegmentedOption<SeriesSplit>[] {
  const options: SegmentedOption<SeriesSplit>[] = [{ value: 'model', label: text.byModel }];
  if (everyProject) options.push({ value: 'project', label: text.byProject });
  if (severalMachines) options.push({ value: 'node', label: text.byNode });
  return options;
}
