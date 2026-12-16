import type { PricingUsageSeries } from '@/api/pricingUsageSeries';
import { useT } from '@/i18n';
import { nodeName, severalNodes, type SyncNodes } from '@/lib/nodes';
import { leftOutNote, wholeCount } from './measures';
import { hostName } from './seriesView';

/** What the amounts are, what has none (yet), and which prices the older ones rest on. */
export function AmountNotes({ amounts, nodes }: { amounts: PricingUsageSeries; nodes: SyncNodes | undefined }) {
  const all = useT();
  const t = all.usageOverview;
  const hosts = amounts.unpriced_hosts.map((harness) => hostName(all, harness));
  // A host without any amount is said once; the others by the models that lack one.
  const leftOut = amounts.unpriced
    .filter(({ harness }) => !amounts.unpriced_hosts.includes(harness))
    .map(({ model, requests }) => ({ name: model ?? t.unknownModel, messages: requests }));
  const firstAmount = amounts.buckets.find(({ values }) => Object.values(values).some((value) => value.amount_usd !== null));
  return (
    <>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
        <span className="font-semibold">{t.amountName}</span>
        <span>{t.amountBasis}</span>
        {hosts.length > 0 && <span>{t.hostsWithoutAmounts(t.listOf(hosts))}</span>}
        {leftOut.length > 0 && <span title={t.leftOutHint} className="cursor-help">{leftOutNote(all, leftOut)}</span>}
        {amounts.pending_requests > 0 && <span role="status">{t.pendingAmounts(wholeCount(amounts.pending_requests))}</span>}
      </div>
      {leftOut.length > 0 && firstAmount === undefined && <p>{t.leftOutHint}</p>}
      {amounts.first_catalogs.map(({ origin, version, in_use_from }) => {
        const since = in_use_from.slice(0, 10);
        if (firstAmount === undefined || firstAmount.start.slice(0, 10) >= since) return null;
        return (
          <p key={origin}>
            {severalNodes(nodes) && `${nodeName(origin, nodes, all)}: `}{t.firstCatalog(since, version)}
          </p>
        );
      })}
    </>
  );
}
