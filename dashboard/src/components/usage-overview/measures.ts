import { LAYER_KEYS, type LayerKey, type StepValue } from '@/api/usageSeries';
import { formatTokenCount } from '@/components/usage/AttributionCard';
import type { Translations } from '@/i18n';
import type { Figure } from './FigureList';

/**
 * A way to count usage. The page draws whichever is selected and knows nothing about it
 * beyond this, so another one is an entry in `measuresOf`. How complete the numbers are
 * (coverage, the state of a step) is the same for every measure and drawn by the page.
 */
export interface Measure {
  id: string;
  /** On the switch. */
  label: string;
  /** What exactly is counted, as the charts name it. */
  name: string;
  read: (value: StepValue) => number | null;
  format: (amount: number) => string;
  /** What a tip lists for some usage, the counted number first. */
  details: (value: StepValue) => Figure[];
}

/** 41.7M, 500K: compact, and without a decimal that says nothing. */
export function compactCount(amount: number): string {
  return formatTokenCount(amount).replace(/\.0+(?=[KMB])/, '');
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
export function layerRows(t: Translations, value: StepValue, first: LayerKey): Figure[] {
  return [first, ...LAYER_KEYS.filter((layer) => layer !== first)].map((layer) => {
    const amount = value[layer];
    return { label: layerName(t, layer), value: amount === null ? t.execution.notMeasured : compactCount(amount) };
  });
}

/** The measures on offer, the one shown first at the front. */
export function measuresOf(t: Translations, layer: LayerKey): Measure[] {
  const text = t.usageOverview;
  const wholeCount = (amount: number) => amount.toLocaleString('en-US');
  return [
    {
      id: 'tokens',
      label: text.measureTokens,
      name: `${layerName(t, layer)} ${text.measureTokens}`,
      read: (value) => value[layer],
      format: compactCount,
      details: (value) => layerRows(t, value, layer),
    },
    {
      id: 'messages',
      label: text.measureMessages,
      name: text.measureMessages,
      read: (value) => value.requests,
      format: wholeCount,
      details: (value) => [{ label: text.measureMessages, value: wholeCount(value.requests) }],
    },
  ];
}
