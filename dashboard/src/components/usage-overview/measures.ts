import { addValues, LAYER_KEYS, type LayerKey, type SeriesStep, type StepValue } from '@/api/usageSeries';
import { formatTokenCount } from '@/components/usage/AttributionCard';
import type { Translations } from '@/i18n';
import type { Figure } from './FigureList';

/** Messages a number does not cover; `name`: of which model, null when only their count is known. */
export interface LeftOut {
  name: string | null;
  messages: number;
}

/** What some usage comes to in a measure. */
export interface Reading {
  /** The number to draw; null when there was usage and none of it has a number in this measure. */
  amount: number | null;
  /** The number in full, for a tip or a table. */
  text: string;
  /** What a tip lists, the counted number first. */
  details: Figure[];
  /** What the number does not cover, the most first; empty when it is all of it. */
  leftOut: LeftOut[];
}

/**
 * A way to count usage. The page draws whichever is selected and knows nothing about it
 * beyond this. How complete the metering is (coverage, the state of a step) is the same
 * for every measure and drawn by the page.
 */
export interface Measure {
  id: string;
  /** On the switch. */
  label: string;
  /** What exactly is counted, as the charts name it. */
  name: string;
  /** What these steps come to, every group or the one given together; null when nothing was used. */
  read: (steps: SeriesStep[], only: string | null) => Reading | null;
  /** A number in short, for a heading or an axis. */
  format: (amount: number) => string;
}

/** A number that does not cover everything is a lower bound, and says so. */
export function atLeast(figure: string, leftOut: LeftOut[]): string {
  return leftOut.length > 0 ? `≥ ${figure}` : figure;
}

/**
 * Whether steps without a number had no usage, not merely none that was metered. Only then may
 * they be called a zero or said to be without use.
 */
export function nothingUsed(steps: SeriesStep[]): boolean {
  return steps.every(({ state }) => state === 'measured');
}

/** What `steps` come to (`sum`) in short, or its mean over `parts`; a dash where there is no number to give. */
export function headline(measure: Measure, steps: SeriesStep[], sum: Reading | null, parts = 1): string {
  if (sum === null) return nothingUsed(steps) ? measure.format(0) : '—';
  return sum.amount === null ? '—' : atLeast(measure.format(sum.amount / parts), sum.leftOut);
}

const NAMED_AT_MOST = 3;

/** One line on what a number does not cover: the largest few by name, the rest together. */
export function leftOutNote(t: Translations, leftOut: LeftOut[]): string {
  const text = t.usageOverview;
  const rest = leftOut.slice(NAMED_AT_MOST);
  const named = leftOut.slice(0, NAMED_AT_MOST).map(({ name, messages }) => text.leftOutItem(name, wholeCount(messages)));
  return text.leftOut([...named, ...(rest.length > 0 ? [text.leftOutRest(rest.length, wholeCount(countLeftOut(rest)))] : [])]);
}

export function countLeftOut(leftOut: LeftOut[]): number {
  return leftOut.reduce((sum, { messages }) => sum + messages, 0);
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
    return used && { ...read(used), leftOut: [] };
  };
}

export function tokensMeasure(t: Translations, layer: LayerKey): Measure {
  const label = t.usageOverview.measureTokens;
  return {
    id: 'tokens',
    label,
    name: `${layerName(t, layer)} ${label}`,
    format: compactCount,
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
    read: reader(({ requests }) => {
      const text = wholeCount(requests);
      return { amount: requests, text, details: [{ label, value: text }] };
    }),
  };
}
