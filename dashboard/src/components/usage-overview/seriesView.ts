// From a series of usage over time to what the charts draw: names, colours, and
// what a tip says about a step.
import {
  OTHER_GROUP, UNASSIGNED,
  type SeriesGroup, type SeriesSplit, type SeriesStep, type UsageSeries,
} from '@/api/usageSeries';
import type { Translations } from '@/i18n';
import { readableHarness } from '@/lib/agentPresentation';
import type { TipContent } from './ChartTip';
import type { Figure } from './FigureList';
import { leftOutNotes, type Measure } from './measures';
import type { ChartColumn } from './StackedColumns';

/** A group as shown: its name and its colour, the same on every chart of the page. */
export interface ShownGroup extends SeriesGroup {
  name: string;
  fill: string;
  /** What a folded group holds: the names, and how many messages each. */
  holds: Figure[];
}

function groupName(
  group: Pick<SeriesGroup, 'key' | 'label'>, split: SeriesSplit, t: Translations, projectNames?: ReadonlyMap<string, string>,
): string {
  const text = t.usageOverview;
  if (group.key === OTHER_GROUP) return text.other;
  if (group.key === UNASSIGNED) return text.unassigned;
  switch (split) {
    case 'model':
      return group.label ?? text.unknownModel;
    case 'project':
      return projectNames?.get(group.key) ?? group.label ?? text.deletedProject(group.key.slice(0, 8));
  }
}

export function shownGroups(series: UsageSeries, t: Translations, projectNames?: ReadonlyMap<string, string>): ShownGroup[] {
  return series.groups.map((group) => ({
    ...group,
    name: groupName(group, series.group_by, t, projectNames),
    fill: `var(--series-${group.color ?? (group.key === UNASSIGNED ? 'unassigned' : 'other')})`,
    holds: group.members.map((member) => ({
      label: groupName(member, series.group_by, t, projectNames),
      value: `${member.requests.toLocaleString('en-US')} ${t.usageOverview.measureMessages}`,
    })),
  }));
}

export function hostName(t: Translations, harness: string): string {
  return readableHarness(harness, t.usageOverview.unknownHost);
}

/** The tip of days on the heatmap, one or many in a row: what they come to in each measure, the page's own in full. */
export function daysTip(steps: SeriesStep[], title: string, options: {
  measure: Measure; summary: Measure[]; only: ShownGroup | null; t: Translations;
}): TipContent {
  const { measure, summary, only, t } = options;
  const readings = summary.flatMap((each) => {
    const shown = each.id === measure.id ? measure : each;
    const reading = shown.read(steps, only?.key ?? null);
    return reading ? [{ shown, reading }] : [];
  });
  return {
    title: only ? `${title} · ${only.name}` : title,
    rows: readings.flatMap(({ shown, reading: { details } }) => (
      shown === measure ? details : [{ label: shown.name, value: details[0].value }])),
    notes: readings.length === 0 ? [t.usageOverview.stepNothing] : readings.flatMap(({ reading }) => leftOutNotes(t, reading)),
  };
}

/** Steps as one stacked column; the groups keep the legend's order from the bottom up. */
export function stepsColumn(steps: SeriesStep[], shown: ShownGroup[], measure: Measure, options: {
  label: string; title: string; only: string | null; soFar: boolean; t: Translations;
}): ChartColumn {
  const whole = measure.read(steps, null);
  const parts = shown.flatMap((group) => {
    const reading = measure.read(steps, group.key);
    return reading ? [{ group, reading }] : [];
  });
  const text = options.t.usageOverview;
  const remarks = steps[0].state === 'upcoming' ? [text.stepAhead]
    : [...(whole ? [] : [text.stepNothing]), ...(options.soFar ? [text.stepSoFar] : [])];
  return {
    key: steps[0].start,
    label: options.label,
    remarks,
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
      notes: [...(whole ? leftOutNotes(options.t, whole) : []), ...remarks],
    },
  };
}
