import { useState, type ReactNode } from 'react';
import { RefreshCw } from 'lucide-react';
import { clockTime } from '@/components/desk/deskModel';
import { useSyncNodes } from '@/api/sync';
import { useRefreshUsage, useUsageImports } from '@/api/usageTransfer';
import { LAYER_KEYS, useUsageSeries, type LayerKey, type SeriesAnswer, type SeriesSplit } from '@/api/usageSeries';
import { SegmentedControl, type SegmentedOption } from '@/components/shared/SegmentedControl';
import { Skeleton } from '@/components/ui/skeleton';
import { useT, type Translations } from '@/i18n';
import { useHarnessChoice } from '@/lib/harnessChoice';
import { hasUsageDeviceFilter, usageDeviceScope } from '@/lib/usageDevices';
import { importedProjectNames } from '@/lib/usageProjects';
import { cn } from '@/lib/utils';
import { useNodeFilter } from '@/stores/nodeFilter';
import { LoadFailed } from './LoadFailed';
import { layerName, messagesMeasure, tokensMeasure, type Measure } from './measures';
import { amountMeasure } from './amountMeasure';
import { PROJECT_DAYS, ProjectUsage, type Period } from './ProjectUsage';
import { ProviderSwitch } from './ProviderSwitch';
import { RecentCards } from './RecentCards';
import { SeriesLegend } from './SeriesLegend';
import { shownGroups } from './seriesView';
import { SummaryTiles } from './SummaryTiles';
import { YearCard } from './YearCard';

/** How the last reload by hand ended: not yet (or under way), failed, or read anew at a time. */
type Reloaded = 'not yet' | 'failed' | { at: string };

/**
 * Usage over time: the overview page and a project's usage tab
 * (docs/usage-overview-design.md section 3). `project` is whose usage: '' for all of it,
 * `unassigned` for what no project owns. The machine comes from the header's filter, the
 * host from the address. Usage adds up by date; a plan limit that resets changes nothing here.
 *
 * Two answers draw everything, split the same way: the year by day, whose end is also
 * the last 30 and 7 days, and the last day by hour. Each brings the usage and what it
 * costs. Where everyone's usage is shown and a project can be chosen (`onProject`), each
 * project's has a row of its own, read apart from those two but along with them.
 *
 * Nothing here tells where this computer's data came from: a text stays only if it holds
 * for any user on any day (docs/usage-overview-design.md section 3.3). The one line on what
 * an amount is sits under the bar; the page's title is the frame's.
 */
export function UsageOverview({ project, onProject, lead, controls, beforeCharts, afterCharts }: {
  project: string;
  onProject?: (key: string) => void;
  /** First in the bar: the faces of usage on the page, the way to the page on a project's tab. */
  lead: ReactNode;
  controls?: ReactNode;
  beforeCharts?: ReactNode;
  afterCharts?: ReactNode;
}) {
  const t = useT();
  const text = t.usageOverview;
  const refresh = useRefreshUsage();
  const { data: nodes } = useSyncNodes();
  const { data: imports } = useUsageImports();
  const node = useNodeFilter((state) => state.node);
  const usageNode = useNodeFilter((state) => state.usageNode);
  const computers = imports ?? [];
  const [measureId, setMeasureId] = useState('amount');
  const [layer, setLayer] = useState<LayerKey>('output_tokens');
  const [wantedSplit, setWantedSplit] = useState<SeriesSplit>('model');
  const [wantedOnly, setWantedOnly] = useState<string | null>(null);
  const [period, setPeriod] = useState<Period>('year');
  const [reloaded, setReloaded] = useState<Reloaded>('not yet');
  const reload = async () => {
    setReloaded('not yet');
    try {
      await refresh({ throwOnError: true });
      setReloaded({ at: new Date().toISOString() });
    } catch (error) {
      console.warn('usage reload failed', error);
      setReloaded('failed');
    }
  };

  const splits = splitOptions(project === '', hasUsageDeviceFilter(nodes, computers), text);
  const split = splits.some(({ value }) => value === wantedSplit) ? wantedSplit : 'model';

  const [harness] = useHarnessChoice();
  const scope = { project, node: usageDeviceScope(node, usageNode, imports), harness };
  const year = useUsageSeries('day', 365, split, scope);
  const day = useUsageSeries('hour', 24, split, scope);
  const projects = useUsageSeries('day', PROJECT_DAYS.year, 'project', scope, { fold: false, enabled: project === '' && onProject !== undefined });
  const error = year.error ?? day.error;

  // A measure counts the steps of the answers it was made for: an amount is looked up in them.
  const measuresOver = (answers: SeriesAnswer[]) => [
    amountMeasure(t, answers.map(({ amounts }) => amounts)), tokensMeasure(t, layer), messagesMeasure(t),
  ];
  const chosen = (measures: Measure[]) => measures.find(({ id }) => id === measureId) ?? measures[0];
  const measures = measuresOver([year.data, day.data].flatMap((answer) => answer ?? []));
  const [amounts] = measures;
  const measure = chosen(measures);

  let body: ReactNode;
  if (error) {
    body = <LoadFailed error={error} />;
  } else if (!year.data || !day.data) {
    body = (
      <div className="space-y-3" role="status" aria-label={t.common.loading}>
        {['h-24', 'h-52', 'h-64'].map((height) => <Skeleton key={height} className={cn('w-full', height)} />)}
      </div>
    );
  } else {
    const { usage } = year.data;
    const projectNames = importedProjectNames(computers, text.transfer);
    const groups = shownGroups(usage, t, nodes, projectNames);
    const only = groups.find(({ key }) => key === wantedOnly) ?? null;
    const pending = year.isPlaceholderData || day.isPlaceholderData;
    body = (
      <div className={cn('space-y-3 transition-opacity', pending && 'opacity-60')} aria-busy={pending}>
        <SummaryTiles series={usage} amounts={amounts} />
        {project === '' && onProject && (
          <ProjectUsage query={projects} measureOf={(answer) => chosen(measuresOver([answer]))}
            period={period} onPeriod={setPeriod} projectNames={projectNames} onProject={onProject} />
        )}
        <YearCard series={usage} measure={measure} only={only} />
        {groups.length > 0 && (
          <SeriesLegend groups={groups} only={only?.key ?? null} onOnly={setWantedOnly} />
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
    <div className="d-page d-usage">
      <div className="d-bar">
        {lead}
        {controls}
        <ProviderSwitch />
        <SegmentedControl label={text.measureLabel} value={measure.id} onChange={setMeasureId}
          options={measures.map(({ id, label }) => ({ value: id, label }))} />
        {measure.id === 'tokens' && (
          <SegmentedControl small label={text.layerLabel} value={layer} onChange={setLayer}
            options={LAYER_KEYS.map((key) => ({ value: key, label: layerName(t, key) }))} />
        )}
        <span className="d-meta end num">
          {typeof reloaded === 'object' && <span role="status">{text.refreshed(clockTime(reloaded.at))}</span>}
          {reloaded === 'failed' && <span role="alert" className="bad">{text.refreshFailed}</span>}
        </span>
        <button type="button" className="d-btn" aria-label={text.refresh} title={text.refresh} onClick={() => void reload()}>
          <RefreshCw className="d-ic" aria-hidden="true" />
        </button>
      </div>
      <p className="d-meta d-basis">{text.amountBasis}</p>
      {beforeCharts}
      {body}
      {afterCharts}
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
