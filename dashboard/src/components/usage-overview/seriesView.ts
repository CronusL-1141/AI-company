// From the answer of /api/usage/series to what the charts draw: names, colours, and
// what a tip says about a step.
import {
  OTHER_GROUP, UNASSIGNED,
  type SeriesGroup, type SeriesSplit, type SeriesStep, type UsageSeries,
} from '@/api/usageSeries';
import type { Translations } from '@/i18n';
import { readableHarness } from '@/lib/agentPresentation';
import { nodeName, type SyncNodes } from '@/lib/nodes';
import type { TipContent } from './ChartTip';
import type { Figure } from './FigureList';
import { leftOutNotes, type Measure, type Reading } from './measures';
import type { ChartColumn } from './StackedColumns';

/** A group as shown: its name and its colour, the same on every chart of the page. */
export interface ShownGroup extends SeriesGroup {
  name: string;
  fill: string;
  /** What a folded group holds: the names, and how many messages each. */
  holds: Figure[];
}

function groupName(
  group: Pick<SeriesGroup, 'key' | 'label'>, split: SeriesSplit, t: Translations,
  nodes: SyncNodes | undefined, projectNames?: ReadonlyMap<string, string>,
): string {
  const text = t.usageOverview;
  if (group.key === OTHER_GROUP) return text.other;
  if (group.key === UNASSIGNED) return text.unassigned;
  switch (split) {
    case 'model':
      return group.label ?? text.unknownModel;
    case 'project':
      return projectNames?.get(group.key) ?? group.label ?? text.deletedProject(group.key.slice(0, 8));
    case 'node':
      return nodeName(group.label, nodes, t);
  }
}

export function shownGroups(
  series: UsageSeries, t: Translations, nodes: SyncNodes | undefined, projectNames?: ReadonlyMap<string, string>,
): ShownGroup[] {
  return series.groups.map((group) => ({
    ...group,
    name: groupName(group, series.group_by, t, nodes, projectNames),
    fill: `var(--usage-series-${group.color ?? (group.key === UNASSIGNED ? 'unassigned' : 'other')})`,
    holds: group.members.map((member) => ({
      label: groupName(member, series.group_by, t, nodes, projectNames),
      value: `${member.requests.toLocaleString('en-US')} ${t.usageOverview.measureMessages}`,
    })),
  }));
}

export function hostName(t: Translations, harness: string): string {
  return readableHarness(harness, t.usageOverview.unknownHost);
}

/** What has to be said about a step besides its numbers; `reading` is what it comes to, null for nothing. */
function stepNotes(reading: Reading | null, t: Translations): string[] {
  return reading ? leftOutNotes(t, reading) : [t.usageOverview.stepNothing];
}

/** The tip of a day in the heatmap: one number, and what it is made of. */
export function dayTip(step: SeriesStep, reading: Reading | null, only: ShownGroup | null, t: Translations): TipContent {
  return {
    title: only ? `${step.start} · ${only.name}` : step.start,
    rows: reading?.details ?? [],
    notes: stepNotes(reading, t),
  };
}

/** A step as a stacked column; the groups keep the legend's order from the bottom up. */
export function stepColumn(step: SeriesStep, shown: ShownGroup[], measure: Measure, options: {
  label: string; title: string; only: string | null; soFar: boolean; t: Translations;
}): ChartColumn {
  const whole = measure.read([step], null);
  const parts = shown.flatMap((group) => {
    const reading = measure.read([step], group.key);
    return reading ? [{ group, reading }] : [];
  });
  return {
    key: step.start,
    label: options.label,
    parts: parts.map(({ group, reading }) => ({
      key: group.key, color: group.fill, amount: reading.amount ?? 0, text: reading.text,
      faded: options.only !== null && options.only !== group.key,
    })),
    tip: {
      title: options.title,
      rows: [
        // What the column stands for, where its parts do not already say it.
        ...(whole && parts.length > 1 ? [whole.details[0]] : []),
        ...[...parts].reverse().map(({ group, reading }) => ({ label: group.name, value: reading.details[0].value, color: group.fill })),
      ],
      notes: [
        ...stepNotes(whole, options.t),
        ...(options.soFar ? [options.t.usageOverview.stepSoFar] : []),
      ],
    },
  };
}
