import type { PricingUsageSeries } from '@/api/pricingUsageSeries';
import type { Translations } from '@/i18n';
import { estimated, formatUsd, roundUsd, sumUsd } from '@/lib/usd';
import { NO_NUMBER, type Measure } from './measures';

/**
 * What usage costs at API prices, read off the answers that came with it (a step is in one of
 * them). Requests without an amount add nothing, and are counted.
 */
export function amountMeasure(t: Translations, answers: PricingUsageSeries[]): Measure {
  const text = t.usageOverview;
  const byStart = new Map(answers.flatMap(({ buckets }) => buckets.map((bucket) => [bucket.start, bucket] as const)));
  return {
    id: 'amount',
    label: text.measureAmount,
    name: text.amountName,
    format: roundUsd,
    say: (amount) => estimated(amount, roundUsd(amount)),
    read: (steps, only) => {
      const values = steps.flatMap(({ start }) => byStart.get(start) ?? [])
        .flatMap((bucket) => (only === null ? Object.values(bucket.values) : bucket.values[only] ?? []));
      if (values.length === 0) return null;
      const leftOut = values.reduce((sum, { unpriced_requests }) => sum + unpriced_requests, 0);
      const amounts = values.flatMap((value) => value.amount_usd ?? []);
      if (amounts.length === 0) {
        return { amount: null, text: NO_NUMBER, details: [{ label: text.amountName, value: NO_NUMBER }], leftOut };
      }
      const sum = sumUsd(amounts);
      const [amount, figure] = [Number(sum), formatUsd(sum) ?? '$0.00'];
      return { amount, text: figure, details: [{ label: text.amountName, value: estimated(amount, figure) }], leftOut };
    },
  };
}
