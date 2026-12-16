import type { PricingUsageSeries } from '@/api/pricingUsageSeries';
import type { UsageImportItem } from '@/api/usageTransfer';
import { useT, type Translations } from '@/i18n';
import type { SyncNodes } from '@/lib/nodes';
import { hasUsageDeviceFilter, usageDeviceName } from '@/lib/usageDevices';
import { leftOutNote, wholeCount } from './measures';
import { hostName } from './seriesView';

/** The current local versions for the hosts represented in this series. */
export function currentCatalogNote(t: Translations, amounts: PricingUsageSeries): string | null {
  const { catalog_version, catalog_versions } = amounts;
  const catalogs = catalog_versions ?? (catalog_version ? [{ harness: 'codex', version: catalog_version }] : []);
  if (catalogs.length === 0) return null;
  const versions = catalogs.map(({ harness, version }) => `${hostName(t, harness)} ${version}`);
  return t.usageOverview.amountHint(t.usageOverview.listOf(versions));
}

/** What the amounts are, what has none (yet), and which prices the older ones rest on. */
export function AmountNotes({ amounts, nodes, imports }: {
  amounts: PricingUsageSeries;
  nodes: SyncNodes | undefined;
  imports: UsageImportItem[];
}) {
  const all = useT();
  const t = all.usageOverview;
  const hosts = amounts.unpriced_hosts.map((harness) => hostName(all, harness));
  // A host without any amount is said once; the others by the models that lack one.
  const leftOut = amounts.unpriced
    .filter(({ harness }) => !amounts.unpriced_hosts.includes(harness))
    .map(({ model, requests }) => ({ name: model ?? t.unknownModel, messages: requests }));
  const unpricedNotes: string[] = [];
  if (hosts.length > 0) unpricedNotes.push(t.hostsWithoutAmounts(t.listOf(hosts)));
  if (leftOut.length > 0) unpricedNotes.push(leftOutNote(all, leftOut));
  const someAmount = amounts.buckets.some(({ values }) => Object.values(values).some((value) => value.amount_usd !== null));
  const showDevice = hasUsageDeviceFilter(nodes, imports);
  return (
    <>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
        <span className="font-semibold">{t.amountName}</span>
        <span>{t.amountBasis}</span>
        {unpricedNotes.map((note) => <span key={note} title={t.leftOutHint} className="cursor-help">{note}</span>)}
        {amounts.pending_requests > 0 && <span role="status">{t.pendingAmounts(wholeCount(amounts.pending_requests))}</span>}
      </div>
      {unpricedNotes.length > 0 && !someAmount && <p>{t.leftOutHint}</p>}
      {amounts.first_catalogs.map(({ origin, harness = 'codex', version, in_use_from }) => {
        const host = hostName(all, harness);
        const describe = harness === 'claude-code' ? t.firstClaudeCatalog : t.firstCatalog;
        const source = showDevice ? `${usageDeviceName(origin, nodes, imports, all)} · ${host}` : host;
        return (
          <p key={JSON.stringify([origin, harness])} className="break-words">
            {describe(source, in_use_from.slice(0, 10), version)}
          </p>
        );
      })}
    </>
  );
}
