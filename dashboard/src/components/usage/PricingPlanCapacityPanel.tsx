import { useRef, useState } from 'react';
import { usePricingPlanCapacity, useResetPricingPlanAnchor } from '@/api/pricingPlanUsage';
import type { PricingPlanCapacityEstimate } from '@/api/pricingPlanUsage';
import { Button } from '@/components/ui/button';
import { ConfirmDialog } from '@/components/shared/ConfirmDialog';
import { useT, type Translations } from '@/i18n';
import { formatDateTimeSystemLocale, parseServerTime } from '@/lib/datetime';
import { accountErrorMessage } from '@/lib/account-connection';
import { formatUsd } from '@/lib/usd';

const LIMIT_DISPLAY_NAMES = new Map<string, string>([
  ['codex', 'Codex'],
  ['codex_bengalfox', 'GPT-5.3-Codex-Spark'],
]);

function canResetPlanAnchor(estimate: PricingPlanCapacityEstimate): boolean {
  const observed = parseServerTime(estimate.observed_at)?.getTime();
  const resets = parseServerTime(estimate.resets_at)?.getTime();
  const now = Date.now();
  return estimate.limit_id === 'codex' && estimate.source === 'codex_local_logs'
    && estimate.status !== 'expired' && Number.isSafeInteger(estimate.window_duration_ms)
    && estimate.window_duration_ms > 0 && Number.isInteger(estimate.used_percent)
    && estimate.used_percent !== null && estimate.used_percent >= 0 && estimate.used_percent <= 100
    && typeof estimate.end_snapshot_id === 'string' && Boolean(estimate.end_snapshot_id.trim())
    && observed !== undefined && resets !== undefined && resets > now && observed <= now
    && observed < resets && observed >= resets - estimate.window_duration_ms;
}

/**
 * Restart the window's count from its latest sample. It asks first (the old start cannot be had
 * back before the window ends), says when it is done, and keeps a refusal in the dialog.
 */
function PricingPlanAnchorResetButton({ estimate, label }: { estimate: PricingPlanCapacityEstimate; label: string }) {
  const t = useT().accountUsage;
  const reset = useResetPricingPlanAnchor(estimate.account_key);
  const pending = useRef(false);
  const [asking, setAsking] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [done, setDone] = useState(false);
  const resetAnchor = async () => {
    if (pending.current || !canResetPlanAnchor(estimate)) return;
    pending.current = true;
    setBusy(true);
    setError('');
    setDone(false);
    try {
      await reset.mutateAsync({ limit_id: 'codex', window_duration_ms: estimate.window_duration_ms });
      setAsking(false);
      setDone(true);
    } catch (error) {
      setError(accountErrorMessage(error, t.connectionUnavailable, t.planAnchorResetError));
    } finally {
      pending.current = false;
      setBusy(false);
    }
  };
  if (!canResetPlanAnchor(estimate)) return null;
  const working = busy || reset.isPending;
  return (
    <div className="mt-4">
      <Button type="button" variant="outline" size="sm" disabled={working}
        aria-busy={working} onClick={() => { setError(''); setDone(false); setAsking(true); }}>
        {working ? t.planAnchorResetting : t.planAnchorReset}
      </Button>
      {done && <p role="status" className="mt-2 text-sm text-success-ink">{t.planAnchorResetDone}</p>}
      <ConfirmDialog
        open={asking}
        title={t.planAnchorResetConfirm}
        lost={t.planAnchorResetLoses}
        scope={t.planAnchorResetScope(label, formatDateTimeSystemLocale(estimate.resets_at))}
        confirmLabel={t.planAnchorReset}
        busyLabel={t.planAnchorResetting}
        busy={working}
        error={error || null}
        onConfirm={resetAnchor}
        onCancel={() => { setAsking(false); setError(''); }}
      />
    </div>
  );
}

/** The line beside the amount's label when there is no amount, and what explains it. */
function missingAmount(estimate: PricingPlanCapacityEstimate, t: Translations['accountUsage']): { label: string; note?: string } {
  if (estimate.status === 'expired') return { label: t.planExpired };
  if (estimate.status === 'collecting') return { label: t.planCollecting };
  switch (estimate.reason_code) {
    case 'local_usage_incomplete':
      return { label: t.planUsageIncomplete, note: estimate.pending_request_count
        ? t.planUsageUnpricedYetNote(estimate.pending_request_count)
        : t.planUsageIncompleteNote(estimate.pending_file_count ?? 0, estimate.pending_bytes ?? 0) };
    case 'local_usage_unavailable':
      return { label: t.planLocalUsageUnavailable, note: t.planLocalUsageUnavailableNote };
    case 'pricing_unavailable':
      return { label: t.planPriceListUnavailable };
    case 'pricing_incomplete':
      return { label: t.planNoPrice };
    default:
      return { label: t.planUnavailable };
  }
}

const NOTICE_CLASS = 'mt-4 rounded-lg border border-warning-line bg-warning-soft p-3 text-sm text-warning-ink';

export function PricingPlanCapacityPanel({ accountKey }: { accountKey: string }) {
  const t = useT().accountUsage;
  const query = usePricingPlanCapacity(accountKey);
  const estimates = (query.data?.pricing_plan_estimates ?? []).filter((item) => item.account_key === accountKey);
  const windowLabel = (duration: number) => duration === 604_800_000 ? t.planWeek
    : duration % 86_400_000 === 0 ? t.planDays(duration / 86_400_000)
      : duration % 3_600_000 === 0 ? t.planHours(duration / 3_600_000) : t.planMinutes(duration / 60_000);

  return (
    <section aria-label={t.planDollarCapacity} className="space-y-3">
      {query.isLoading && <p role="status" className="text-sm text-muted-foreground">{t.planCollecting}</p>}
      {query.isError && <p role="alert" className="rounded-lg border border-destructive-line p-3 text-sm">{accountErrorMessage(query.error, t.connectionUnavailable, t.saveError)}</p>}
      {!query.isLoading && !query.isError && estimates.length === 0 && <p className="rounded-lg border p-5 text-sm text-muted-foreground">{t.planUnavailable}</p>}
      <div className="grid gap-4 lg:grid-cols-2">{estimates.map((estimate) => {
        // An amount only with an estimate: usage still being read never shows as a smaller number.
        const amount = estimate.status === 'estimated' ? formatUsd(estimate.estimated_total_usd) : null;
        const missing = amount === null ? missingAmount(estimate, t) : null;
        const limitName = LIMIT_DISPLAY_NAMES.get(estimate.limit_id) ?? estimate.limit_id;
        // Unpriced usage adds nothing to the amount: name the models so $0 never reads as "spent nothing".
        const unpricedModels = (estimate.unpriced_models ?? []).filter((model) => Boolean(model.trim()));
        const unattributed = estimate.unattributed_request_count ?? 0;
        return (
          <article key={estimate.account_key + '-' + estimate.limit_id + '-' + estimate.window_duration_ms + '-' + estimate.resets_at}
            className="rounded-xl border bg-card p-5" aria-label={limitName + ' ' + windowLabel(estimate.window_duration_ms)}>
            <header className="mb-5 flex flex-wrap items-center justify-between gap-2">
              <h2 className="font-semibold">{windowLabel(estimate.window_duration_ms)}</h2>
              <span className="text-xs text-muted-foreground">{limitName}
                <span className="ml-2">{t.planLocalSampleEstimate}</span>
              </span>
            </header>
            <dl className="grid grid-cols-2 gap-4">
              <div><dt className="text-sm text-muted-foreground">{t.planDollarCapacity}</dt>
                <dd className="mt-2 break-words tabular-nums" data-dimension="money_usd">
                  <span className={missing === null ? 'text-3xl font-semibold tracking-tight' : 'text-lg font-medium'}>{missing?.label ?? amount}</span>
                  {/* 只说明金额口径，不展示档位构成（用户 2026-10-16 裁定）；没有金额就不出说明。 */}
                  {missing === null && <p className="mt-1 text-xs text-muted-foreground">{t.planApiEquivalent}</p>}
                </dd>
              </div>
              <div><dt className="text-sm text-muted-foreground">{t.planUsed}</dt>
                <dd className="mt-2 text-3xl font-semibold tracking-tight tabular-nums">
                  {estimate.status === 'expired' ? <span className="text-lg font-medium">{t.planExpired}</span>
                    : estimate.used_percent === null ? <span className="text-lg font-medium">{t.planUnavailable}</span> : estimate.used_percent + '%'}
                </dd>
              </div>
            </dl>
            {missing?.note && <p role="note" data-testid="usage-incomplete" className={NOTICE_CLASS}>{missing.note}</p>}
            {unpricedModels.length > 0 && <p role="note" data-testid="unpriced-models" className={NOTICE_CLASS}>
              {t.planUnpricedModels(unpricedModels, estimate.unpriced_request_count ?? null)}
            </p>}
            {unattributed > 0 && <p data-testid="unattributed-requests" className="mt-4 text-sm text-muted-foreground">
              {t.planUnattributed(unattributed)}
            </p>}
            {Boolean(estimate.price_verification?.length) && <details className="mt-4 border-t pt-3 text-xs">
              <summary className="cursor-pointer font-medium">{t.priceSource}
                {estimate.price_verification?.some((signal) => signal.status !== 'fresh' || signal.missing_price)
                  && <span className="ml-2 text-warning-ink">{t.priceReviewNeeded}</span>}
              </summary>
              {estimate.price_catalogs?.map((used, index, all) => <p key={used.in_use_from} data-testid="catalog-used" className="mt-2 text-muted-foreground">
                <span className="font-mono">{used.version}</span>
                {/* The first also covers usage from before it was noted, so it has no start to show. */}
                {all.length > 1 && t.priceCatalogUse(used.request_count, index > 0 ? formatDateTimeSystemLocale(used.in_use_from) : null)}
              </p>)}
              <p className="mt-2 text-muted-foreground">{t.priceVerificationScope}</p>
              <ul className="mt-2 space-y-2" aria-label={t.priceSource}>
                {estimate.price_verification?.map((signal) => <li key={signal.model}>
                  <span className="font-mono">{signal.model}</span>
                  {signal.canonical_model && signal.canonical_model !== signal.model
                    && <span className="text-muted-foreground"> → {signal.canonical_model}</span>}
                  {signal.missing_price && <p className="text-warning-ink">{t.priceMissing}</p>}
                  {signal.status === 'stale' && <p className="text-warning-ink">{t.priceStale}</p>}
                  {signal.status === 'unverified' && <p className="text-warning-ink">{t.priceUnverified}</p>}
                  {/* Fetched rates were checked by no one: their time is the fetch, never a verification. */}
                  {signal.verification === 'fetched' ? signal.verified_at
                    && <p className="text-muted-foreground">{t.priceFetchedAt(formatDateTimeSystemLocale(signal.verified_at))}</p>
                    : <>
                      {signal.status === 'fresh' && <p className="text-muted-foreground">{t.priceRecentlyVerified}</p>}
                      {signal.verified_at && <p className="text-muted-foreground">{t.verifiedAt}: {formatDateTimeSystemLocale(signal.verified_at)}</p>}
                    </>}
                </li>)}
              </ul>
            </details>}
            <PricingPlanAnchorResetButton estimate={estimate} label={limitName + ' ' + windowLabel(estimate.window_duration_ms)} />
          </article>
        );
      })}</div>
    </section>
  );
}
