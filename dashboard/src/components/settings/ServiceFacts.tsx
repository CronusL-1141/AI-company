import { API_BASE } from '@/api/client';
import { useApiVersion, type ServiceHealth } from '@/api/health';
import { useT, type Translations } from '@/i18n';

type Texts = Translations['settings'];

/** The rows of what the running service says of itself; a value it does not give reads "unknown". */
function facts(health: ServiceHealth | undefined, t: Texts): Array<[string, string | undefined, boolean]> {
  const source = health?.provider;
  const kind = source ? t.sourceKinds[source.kind as keyof Texts['sourceKinds']] ?? source.kind : undefined;
  return [
    [t.version, health?.version ? `v${health.version}` : undefined, false],
    [t.serviceAddress, API_BASE || globalThis.location?.origin, true],
    [t.database, health?.db_path, true],
    [t.dataDir, health?.data_dir, true],
    [t.claudeConfigDir, health?.cc_config_dir, true],
    [t.runningFrom, source ? `${kind} · ${source.code_root}` : undefined, true],
  ];
}

/**
 * The running service as it reports itself (GET /api/health, already read by every page): its
 * version, address and where its data lives. Read only; nothing here changes the service.
 */
export function ServiceFacts() {
  const all = useT();
  const t = all.settings;
  const health = useApiVersion();
  if (health.isLoading) return <p role="status" className="d-none">{t.reading}</p>;
  return (
    <>
      {health.error && <p role="alert" className="d-none bad">{all.common.loadFailed(health.error.message)}</p>}
      <dl className="d-setfacts" data-testid="service-facts">
        {facts(health.data, t).map(([label, value, path]) => (
          <div key={label}>
            <dt>{label}</dt>
            <dd className={path && value ? 'font-mono' : undefined}>{value ?? <span className="nil">{t.unreadable}</span>}</dd>
          </div>
        ))}
      </dl>
    </>
  );
}
