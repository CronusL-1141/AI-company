// From the answer of /api/usage/series to what the charts draw: names, colours, the
// words for a step that is not a plain number, and the days a sum does not fully cover.
import {
  addValues, OTHER_GROUP, UNASSIGNED,
  type SeriesGroup, type SeriesSplit, type SeriesStep, type UsageSeries,
} from '@/api/usageSeries';
import type { Translations } from '@/i18n';
import { readableHarness } from '@/lib/agentPresentation';
import { nodeName, type SyncNodes } from '@/lib/nodes';
import type { TipContent } from './ChartTip';
import type { Figure } from './FigureList';
import type { Measure } from './measures';
import type { ChartColumn } from './StackedColumns';

/** A group as shown: its name and its colour, the same on every chart of the page. */
export interface ShownGroup extends SeriesGroup {
  name: string;
  fill: string;
  /** What a folded group holds: the names, and how many messages each. */
  holds: Figure[];
}

function groupName(group: Pick<SeriesGroup, 'key' | 'label'>, split: SeriesSplit, t: Translations, nodes: SyncNodes | undefined): string {
  const text = t.usageOverview;
  if (group.key === OTHER_GROUP) return text.other;
  if (group.key === UNASSIGNED) return text.unassigned;
  switch (split) {
    case 'model':
      return group.label ?? text.unknownModel;
    case 'project':
      return group.label ?? text.deletedProject(group.key.slice(0, 8));
    case 'node':
      return nodeName(group.label, nodes, t);
  }
}

export function shownGroups(series: UsageSeries, t: Translations, nodes: SyncNodes | undefined): ShownGroup[] {
  return series.groups.map((group) => ({
    ...group,
    name: groupName(group, series.group_by, t, nodes),
    fill: `var(--usage-series-${group.color ?? (group.key === UNASSIGNED ? 'unassigned' : 'other')})`,
    holds: group.members.map((member) => ({
      label: groupName(member, series.group_by, t, nodes),
      value: `${member.requests.toLocaleString('en-US')} ${t.usageOverview.measureMessages}`,
    })),
  }));
}

export function hostName(t: Translations, harness: string): string {
  return readableHarness(harness, t.usageOverview.unknownHost);
}

/** What has to be said about a step besides its number; `used` is whether it has one. */
function stepNotes(step: SeriesStep, used: boolean, t: Translations): string[] {
  const text = t.usageOverview;
  switch (step.state) {
    case 'no_record':
      return [text.stepNoRecord];
    case 'unmeasured':
      return [text.stepUnmeasured(Object.values(step.unmeasured).reduce((sum, count) => sum + count, 0))];
    case 'partial':
      return Object.entries(step.unmeasured).map(([harness, count]) => text.stepMissing(hostName(t, harness), count));
    case 'measured':
      return [...(used ? [] : [text.stepNothing]), ...(step.complete ? [] : [text.stepIncomplete])];
  }
}

/** One step's amount in a measure: every group, or the one the legend singles out. */
export function stepAmount(step: SeriesStep, measure: Measure, only: string | null): number {
  const value = only === null ? addValues(Object.values(step.values)) : step.values[only];
  return value ? measure.read(value) ?? 0 : 0;
}

/** The tip of a day in the heatmap: one number, and what it is made of. */
export function dayTip(step: SeriesStep, measure: Measure, only: ShownGroup | null, t: Translations): TipContent {
  const value = only === null ? addValues(Object.values(step.values)) : step.values[only.key] ?? null;
  return {
    title: only ? `${step.start} · ${only.name}` : step.start,
    rows: value === null ? [] : measure.details(value),
    notes: stepNotes(step, value !== null, t),
  };
}

const KNOWN = { measured: 'all', partial: 'part', unmeasured: 'none', no_record: 'all' } as const;

/** A step as a stacked column; the groups keep the legend's order from the bottom up. */
export function stepColumn(step: SeriesStep, shown: ShownGroup[], measure: Measure, options: {
  label: string; title: string; only: string | null; soFar: boolean; t: Translations;
}): ChartColumn {
  const used = shown.filter((group) => step.values[group.key]);
  const amount = (group: ShownGroup) => measure.read(step.values[group.key]) ?? 0;
  return {
    key: step.start,
    label: options.label,
    parts: used.map((group) => ({
      key: group.key, color: group.fill, amount: amount(group),
      faded: options.only !== null && options.only !== group.key,
    })),
    known: KNOWN[step.state],
    tip: {
      title: options.title,
      rows: [...used].reverse().map((group) => (
        { label: group.name, value: measure.format(amount(group)), color: group.fill })),
      notes: [
        ...stepNotes(step, used.length > 0, options.t),
        ...(options.soFar ? [options.t.usageOverview.stepSoFar] : []),
      ],
    },
  };
}

/** First and last of the recorded days whose usage is not all in the numbers; null when every day is. */
export function incompleteDays(steps: SeriesStep[]): [string, string] | null {
  const days = steps.filter((step) => step.state !== 'no_record' && !step.complete).map((step) => step.start);
  return days.length === 0 ? null : [days[0], days[days.length - 1]];
}

/** `UTC-8`, `UTC+5:45`. */
export function offsetName(minutes: number): string {
  const size = Math.abs(minutes);
  const rest = size % 60;
  return `UTC${minutes < 0 ? '-' : '+'}${Math.floor(size / 60)}${rest ? `:${String(rest).padStart(2, '0')}` : ''}`;
}
