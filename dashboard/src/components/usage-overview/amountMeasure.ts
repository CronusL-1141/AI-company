import type { PricingUsageSeries, PricingUsageSeriesBucket } from '@/api/pricingUsageSeries';
import type { Translations } from '@/i18n';
import { formatUsd, roundUsd, sumUsd } from '@/lib/usd';
import { atLeast, type LeftOut, type Measure } from './measures';

/**
 * What usage costs at API prices, read off the answers that came with it (a step is in one of
 * them). Requests without an amount add nothing: they are named, and make the number a lower bound.
 */
export function amountMeasure(t: Translations, answers: PricingUsageSeries[]): Measure {
  const text = t.usageOverview;
  const byStart = new Map(answers.flatMap(({ buckets }) => buckets.map((bucket) => [bucket.start, bucket] as const)));
  const models = new Map(answers.flatMap(({ unpriced }) => (
    unpriced.map(({ key, model }) => [key, model ?? text.unknownModel] as const))));
  return {
    id: 'amount',
    label: text.measureAmount,
    name: text.amountName,
    format: roundUsd,
    read: (steps, only) => {
      const buckets = steps.flatMap(({ start }) => byStart.get(start) ?? []);
      const values = buckets.flatMap((bucket) => (only === null ? Object.values(bucket.values) : bucket.values[only] ?? []));
      if (values.length === 0) return null;
      const leftOut = leftOutOf(buckets, only, models);
      const amounts = values.flatMap((value) => value.amount_usd ?? []);
      const sum = amounts.length > 0 ? sumUsd(amounts) : null;
      const figure = sum === null ? text.noAmount : atLeast(formatUsd(sum) ?? '$0.00', leftOut);
      return {
        amount: sum === null ? null : Number(sum),
        text: figure,
        details: [{ label: text.amountName, value: figure }],
        leftOut,
      };
    },
  };
}

/** The requests without an amount, by model; of a single group, under its own name where that is a model. */
function leftOutOf(buckets: PricingUsageSeriesBucket[], only: string | null, models: Map<string, string>): LeftOut[] {
  const counts = new Map<string, number>();
  for (const bucket of buckets) {
    const unpriced = only === null ? bucket.unpriced : { [only]: bucket.values[only]?.unpriced_requests ?? 0 };
    for (const [key, requests] of Object.entries(unpriced)) counts.set(key, (counts.get(key) ?? 0) + requests);
  }
  return [...counts]
    .filter(([, messages]) => messages > 0)
    .map(([key, messages]) => ({ name: models.get(key) ?? null, messages }))
    .sort((a, b) => b.messages - a.messages);
}
