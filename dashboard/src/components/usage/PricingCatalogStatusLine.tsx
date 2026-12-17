import { usePricingAutoUpdate } from '@/api/pricingAutoUpdate';
import type { PricingCatalogInUse } from '@/api/pricingPlanUsage';
import { useT } from '@/i18n';
import { formatDateTimeSystemLocale } from '@/lib/datetime';

export function PricingCatalogStatusLine({ accountCatalog }: { accountCatalog: PricingCatalogInUse | null | undefined }) {
  const t = useT().accountUsage;
  const { data } = usePricingAutoUpdate();
  const claudeCatalog = data?.claude_catalog;
  if (!accountCatalog && !claudeCatalog) return null;

  const catalogs = [
    { name: 'Codex', catalog: accountCatalog },
    { name: 'Claude', catalog: claudeCatalog },
  ];
  return (
    <section aria-label={t.catalogStatusTitle} className="min-w-0 rounded-lg border bg-card px-4 py-3 text-sm">
      <dl data-testid="catalog-status" className="divide-y">
        {catalogs.map(({ name, catalog }) => catalog && (
          <div key={name} className="grid gap-1 py-2 sm:grid-cols-[5rem_minmax(0,1fr)]">
            <dt className="font-medium">{name}</dt>
            <dd className="min-w-0 text-muted-foreground [overflow-wrap:anywhere]">
              {t.catalogVersionAt(catalog.version, formatDateTimeSystemLocale(catalog.verified_at))}
            </dd>
          </div>
        ))}
      </dl>
    </section>
  );
}
