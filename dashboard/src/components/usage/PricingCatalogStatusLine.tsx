import { usePricingAutoUpdate, useSetPricingAutoUpdate } from '@/api/pricingAutoUpdate';
import type { PricingAutoUpdate } from '@/api/pricingAutoUpdate';
import { usePricingPlanCapacity } from '@/api/pricingPlanUsage';
import type { PricingCatalogInUse } from '@/api/pricingPlanUsage';
import { Switch } from '@/components/ui/switch';
import { useT } from '@/i18n';
import { formatDateTimeSystemLocale } from '@/lib/datetime';
import { accountErrorMessage } from '@/lib/account-connection';

type Texts = ReturnType<typeof useT>['accountUsage'];

/** One sentence per fact: the catalog the estimates used, then why it may not be the expected one. */
function statusSentences(catalog: PricingCatalogInUse, auto: PricingAutoUpdate | undefined, t: Texts): string[] {
  const at = (value: string) => formatDateTimeSystemLocale(value);
  const fetched = catalog.verification === 'fetched';
  const sentences = [catalog.origin === 'local' ? t.catalogFromLiteLLM(catalog.version, at(catalog.verified_at))
    : catalog.origin === 'env' ? t.catalogConfigured(catalog.version, at(catalog.verified_at), fetched)
      : t.catalogBuiltIn(catalog.version, at(catalog.verified_at))];
  if (catalog.local_problem === 'invalid') sentences.push(t.catalogLocalInvalid);
  const attempt = auto?.last_attempt;
  if (catalog.origin !== 'env' && attempt?.outcome === 'failed' && attempt.error) {
    const detail = attempt.error_model ? ` (${attempt.error_model})`
      : attempt.error_status ? ` (HTTP ${attempt.error_status})` : '';
    sentences.push(t.catalogLastFailed(at(attempt.started_at), t.catalogErrors[attempt.error] + detail));
  }
  if (catalog.origin !== 'env' && auto && !auto.enabled) sentences.push(t.catalogAutoOff);
  return sentences;
}

/** The catalog this account read priced with, and the switch for its automatic refresh. */
export function PricingCatalogStatusLine({ accountKey }: { accountKey: string }) {
  const t = useT().accountUsage;
  const catalog = usePricingPlanCapacity(accountKey).data?.price_catalog;
  const auto = usePricingAutoUpdate();
  const update = useSetPricingAutoUpdate();
  if (catalog === undefined) return null;  // still reading, or an older server
  if (catalog === null) {
    return <p role="alert" className="rounded-lg border border-destructive/40 p-3 text-sm">{t.catalogStatusUnavailable}</p>;
  }
  return (
    <section aria-label={t.catalogStatusTitle}
      className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 rounded-lg border px-4 py-3 text-sm">
      <p data-testid="catalog-status" className="max-w-3xl text-muted-foreground">
        {statusSentences(catalog, auto.data, t).join(t.catalogSentenceGap)}
      </p>
      {catalog.origin !== 'env' && auto.data && <label className="flex items-center gap-2">
        <Switch checked={auto.data.enabled} disabled={update.isPending}
          onCheckedChange={(checked: boolean) => update.mutate(checked)} />
        <span>{t.catalogAutoUpdate}</span>
      </label>}
      {auto.isError && <p role="alert" className="w-full text-destructive">
        {accountErrorMessage(auto.error, t.connectionUnavailable, t.catalogStatusUnavailable)}
      </p>}
      {update.isError && <p role="alert" className="w-full text-destructive">
        {accountErrorMessage(update.error, t.connectionUnavailable, t.saveError)}
      </p>}
    </section>
  );
}
