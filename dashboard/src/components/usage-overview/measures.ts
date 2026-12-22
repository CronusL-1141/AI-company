import { addValues, LAYER_KEYS, type LayerKey, type SeriesStep, type StepValue } from '@/api/usageSeries';
import type { Translations } from '@/i18n';
import { formatTokenCount } from '@/lib/usageCount';
import type { Figure } from './FigureList';

/** What some usage comes to in a measure. */
export interface Reading {
  /** The number to draw; null when there was usage and none of it has a number in this measure. */
  amount: number | null;
  /** The number in full, as a table has it. */
  text: string;
  /** What a tip lists, the counted number first. */
  details: Figure[];
  /** Requests that are not in the number. */
  leftOut: number;
}

/** A way to count usage. The page draws whichever is selected and knows nothing about it beyond this. */
export interface Measure {
  id: string;
  /** On the switch. */
  label: string;
  /** What exactly is counted, as the charts name it. */
  name: string;
  /** What these steps come to, every group or the one given together; null when nothing was used. */
  read: (steps: SeriesStep[], only: string | null) => Reading | null;
  /** A number in short, on an axis. */
  format: (amount: number) => string;
  /** The same where it is read on its own: an estimate says that it is one. */
  say: (amount: number) => string;
}

/** Where there was usage and none of it has a number. */
export const NO_NUMBER = '—';

/** Whether steps without a number had no usage, not merely none that was metered. Only then is their sum a zero. */
export function nothingUsed(steps: SeriesStep[]): boolean {
  return steps.every(({ state }) => state === 'measured' || state === 'upcoming');
}

/** What `steps` come to (`sum`) in short, or its mean over `parts`; a dash where there is no number to give. */
export function headline(measure: Measure, steps: SeriesStep[], sum: Reading | null, parts = 1): string {
  if (sum === null) return nothingUsed(steps) ? measure.say(0) : NO_NUMBER;
  return stated(measure, sum, parts);
}

/** A number in short, or its mean over `parts`, as it is read on its own. */
export function stated(measure: Measure, { amount }: Reading, parts = 1): string {
  return amount === null ? NO_NUMBER : measure.say(amount / parts);
}

/** What a tip says besides its numbers: how many requests are not in them, if any. */
export function leftOutNotes(t: Translations, { leftOut }: Reading): string[] {
  return leftOut > 0 ? [t.usageOverview.leftOut(wholeCount(leftOut))] : [];
}

export function wholeCount(amount: number | bigint): string {
  return (typeof amount === 'number' ? Math.round(amount) : amount).toLocaleString('en-US');
}

/** 41.7M, 500K: compact, and without a decimal that says nothing. */
export function compactCount(amount: number): string {
  return formatTokenCount(Math.round(amount)).replace(/\.0+(?=[KMB])/, '');
}

export function layerName(t: Translations, layer: LayerKey): string {
  const text = t.usageOverview;
  return {
    output_tokens: text.layerOutput,
    input_tokens: text.layerInput,
    cache_creation_tokens: text.layerCacheWrite,
    cache_read_tokens: text.layerCacheRead,
  }[layer];
}

/** The four layers side by side, `first` at the top. They are never added up: cache reads would drown the rest. */
function layerRows(t: Translations, value: StepValue, first: LayerKey): Figure[] {
  return [first, ...LAYER_KEYS.filter((layer) => layer !== first)].map((layer) => {
    const amount = value[layer];
    return { label: layerName(t, layer), value: amount === null ? t.execution.notMeasured : compactCount(amount) };
  });
}

/** Reads a number off the usage itself: all of it has one. */
function reader(read: (value: StepValue) => Omit<Reading, 'leftOut'>): Measure['read'] {
  return (steps, only) => {
    const used = addValues(steps.flatMap((step) => (only === null ? Object.values(step.values) : step.values[only] ?? [])));
    return used && { ...read(used), leftOut: 0 };
  };
}

export function tokensMeasure(t: Translations, layer: LayerKey): Measure {
  const label = t.usageOverview.measureTokens;
  return {
    id: 'tokens',
    label,
    name: `${layerName(t, layer)} ${label}`,
    format: compactCount,
    say: compactCount,
    read: reader((value) => {
      const amount = value[layer] ?? 0;
      return { amount, text: compactCount(amount), details: layerRows(t, value, layer) };
    }),
  };
}

export function messagesMeasure(t: Translations): Measure {
  const label = t.usageOverview.measureMessages;
  return {
    id: 'messages',
    label,
    name: label,
    format: wholeCount,
    say: wholeCount,
    read: reader(({ requests }) => {
      const text = wholeCount(requests);
      return { amount: requests, text, details: [{ label, value: text }] };
    }),
  };
}
