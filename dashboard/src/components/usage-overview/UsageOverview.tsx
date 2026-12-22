import { useRef, useState, type ReactNode } from 'react';
import { useUsageImports } from '@/api/usageTransfer';
import { LAYER_KEYS, type LayerKey, type SeriesAnswer, type SeriesSplit } from '@/api/usageSeries';
import { SegmentedControl, type SegmentedOption } from '@/components/shared/SegmentedControl';
import { Skeleton } from '@/components/ui/skeleton';
import { useT, type Translations } from '@/i18n';
import { useHarnessChoice } from '@/lib/harnessChoice';
import { importedProjectNames } from '@/lib/usageProjects';
import { isOneDay, type DayRange } from '@/lib/usageRange';
import { cn } from '@/lib/utils';
import { LoadFailed } from './LoadFailed';
import { layerName, messagesMeasure, tokensMeasure } from './measures';
import { amountMeasure } from './amountMeasure';
import { ProviderSwitch } from './ProviderSwitch';
import { RangeBar } from './RangeBar';
import { RangeCharts, type Measures } from './RangeCharts';
import { Reload } from './Reload';
import { useChosenRange } from './useChosenRange';
import { useRangeUsage } from './useRangeUsage';

/**
 * Usage over time: the overview page and a project's usage tab
 * (docs/usage-overview-design.md section 3). `project` is whose usage: '' for all of it,
 * `unassigned` for what no project owns; every machine's and every imported computer's together.
 * The host and the range of time come from the address. Usage adds up by date; a plan limit that
 * resets changes nothing here.
 *
 * One range counts for all of it, set in the bar over the charts or on the heatmap, which itself
 * always shows the year. Where everyone's usage is shown and a project can be chosen (`onProject`),
 * each project has a row of its own.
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
  const page = useRef<HTMLDivElement>(null);
  const { data: imports } = useUsageImports();
  const [measureId, setMeasureId] = useState('amount');
  const [layer, setLayer] = useState<LayerKey>('output_tokens');
  const [wantedSplit, setWantedSplit] = useState<SeriesSplit>('model');
  const [only, setOnly] = useState<string | null>(null);

  const splits = splitOptions(project === '', text);
  const split = splits.some(({ value }) => value === wantedSplit) ? wantedSplit : 'model';

  const [harness] = useHarnessChoice();
  const scope = { project, harness };
  const { range: asked, choose, clear } = useChosenRange(page);
  const { usage, range, days, pending, error } = useRangeUsage(asked, split, scope);
  const pick = (picked: DayRange) => {
    const again = typeof range !== 'string' && isOneDay(picked) && isOneDay(range) && picked.first === range.first;
    if (again) clear();
    else choose(picked);
  };

  // A measure counts the steps of the answers it was made for: an amount is looked up in them.
  const measuresOver = (answers: SeriesAnswer[]): Measures => {
    const amounts = amountMeasure(t, answers.map((answer) => answer.amounts));
    const options = [amounts, tokensMeasure(t, layer), messagesMeasure(t)];
    return { options, amounts, measure: options.find(({ id }) => id === measureId) ?? amounts };
  };
  const { options, measure } = measuresOver([]);

  let body: ReactNode;
  if (error) {
    body = <LoadFailed error={error} />;
  } else if (!usage || !days) {
    body = (
      <div className="space-y-3" role="status" aria-label={t.common.loading}>
        {['h-24', 'h-52', 'h-64'].map((height) => <Skeleton key={height} className={cn('w-full', height)} />)}
      </div>
    );
  } else {
    body = (
      <RangeCharts usage={usage} pending={pending} choice={{ range, days, recorded: usage.recorded, onPick: pick }}
        measuresOver={measuresOver} projectNames={importedProjectNames(imports ?? [], text.transfer)}
        onProject={project === '' ? onProject : undefined}
        only={only} onOnly={setOnly}
        splitControl={splits.length > 1 && (
          <SegmentedControl small label={text.splitLabel} options={splits} value={split} onChange={setWantedSplit} />
        )} />
    );
  }

  return (
    <div className="d-page d-usage" ref={page}>
      <div className="d-bar">
        {lead}
        {controls}
        <ProviderSwitch />
        {/* One item of the bar, so that the refresh button never goes to a row alone. */}
        <div className="flex grow flex-wrap items-center gap-2.5">
          <SegmentedControl label={text.measureLabel} value={measure.id} onChange={setMeasureId}
            options={options.map(({ id, label }) => ({ value: id, label }))} />
          {measure.id === 'tokens' && (
            <SegmentedControl small label={text.layerLabel} value={layer} onChange={setLayer}
              options={LAYER_KEYS.map((key) => ({ value: key, label: layerName(t, key) }))} />
          )}
          <Reload />
        </div>
      </div>
      <p className="d-meta d-basis">{text.amountBasis}</p>
      {beforeCharts}
      <RangeBar range={range} days={days} recorded={usage?.recorded ?? null} onRange={choose} onClear={clear} />
      {body}
      {afterCharts}
    </div>
  );
}

/** The splits that say something here: by model, and by project where there is more than one. Never by machine. */
function splitOptions(everyProject: boolean, text: Translations['usageOverview']): SegmentedOption<SeriesSplit>[] {
  const options: SegmentedOption<SeriesSplit>[] = [{ value: 'model', label: text.byModel }];
  if (everyProject) options.push({ value: 'project', label: text.byProject });
  return options;
}
