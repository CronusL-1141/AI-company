import { useSearchParams } from 'react-router-dom';
import { FoldBox } from '@/components/desk/Fold';
import { Tally } from '@/components/desk/Tally';
import { useT, type Translations } from '@/i18n';
import { formatDateTimeSystemLocale } from '@/lib/datetime';
import { withParam } from '@/lib/searchParams';
import { cn } from '@/lib/utils';
import {
  useAssetBackupStatus,
  type AssetBackupStatus,
  type AssetHost,
  type AssetRootStatus,
} from '@/api/assets';

// /assets: the workflow backup, read-only. Claude Code and Codex are separate faces with separate
// folders: their assets are never shown in one list. The face shown is in the address.

type Texts = Translations['assets'];

const HOSTS: Array<[AssetHost, string]> = [['claude', 'Claude Code'], ['codex', 'Codex']];

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 ** 2) return `${(bytes / 1024).toFixed(1)} KB`;
  if (bytes < 1024 ** 3) return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
  return `${(bytes / 1024 ** 3).toFixed(2)} GB`;
}

/** One enrolled folder: where it is and when it was backed up, what is in the backup, what was held back. */
function RootPanel({ root, t }: { root: AssetRootStatus; t: Texts }) {
  const counts = Object.entries(root.backed_up).sort(([a], [b]) => a.localeCompare(b));
  const held = Object.entries(root.not_backed_up);
  return (
    <section className="d-panel" aria-label={root.path}>
      <header className="d-asset-head">
        <h2 className="d-head cut" title={root.path}>{root.path}</h2>
        <span className={cn('d-tag', root.status === 'enrolled' ? 'ok' : 'mute')}>{root.status === 'enrolled' ? t.enrolled : t.ignored}</span>
        {!root.this_machine && <span className="d-tag mute">{t.otherMachine}</span>}
      </header>
      <p className="d-meta num">
        <span>{t.profile}: {root.profile || '—'}</span>
        <span>{t.lastBackup}: {formatDateTimeSystemLocale(root.last_backup_at)}</span>
      </p>
      {root.stopped && <p role="alert" className="d-trouble inline">{t.stopped(root.stopped)}</p>}
      {counts.length === 0
        ? <p className="d-none">{t.nothingYet}</p>
        : <Tally label={t.backedUp} items={counts.map(([category, n]) => ({ key: category, label: t.category(category), value: n }))} />}
      {held.length > 0 && (
        <div className="d-block">
          <h3>{t.notBackedUp}</h3>
          {held.map(([state, group]) => (
            <FoldBox key={state} section={`held-${state}`} label={<>{t.state(state)} <span className="num">{group.total}</span></>}>
              <ul className="d-fold-body d-paths">
                {group.items.map((item) => <li key={`${state}:${item.rel_path}`}>{item.rel_path}</li>)}
              </ul>
            </FoldBox>
          ))}
        </div>
      )}
    </section>
  );
}

function HostPanel({ host, t }: { host: AssetHost; t: Texts }) {
  const status = useAssetBackupStatus(host);
  if (status.isLoading) return <p role="status" className="d-none">{t.loading}</p>;
  if (status.isError || !status.data) return <p role="alert" className="d-trouble inline">{t.loadError}</p>;
  const data: AssetBackupStatus = status.data;
  return (
    <>
      {data.warnings.map((warning) => (
        <p key={warning.code} role="alert" className="d-trouble inline">
          {warning.code === 'storage_over_limit'
            ? t.storageOverLimit(formatBytes(warning.stored_bytes))
            : t.diskLow(Math.round(warning.free_ratio * 100))}
        </p>
      ))}
      {data.machine_refusal && <p role="alert" className="d-trouble inline">{data.machine_refusal}</p>}
      {data.pending_findings.total > 0 && (
        <section className="d-panel d-findings" aria-labelledby="asset-findings">
          <h2 id="asset-findings" className="d-head">{t.findings(data.pending_findings.total)}</h2>
          <ul className="d-paths">
            {data.pending_findings.items.map((finding) => (
              <li key={finding.finding_id}>{finding.rel_path} · {finding.rule} · {t.line(finding.line)}</li>
            ))}
          </ul>
          <p className="sub">{t.findingsHint}</p>
        </section>
      )}
      {data.roots.length === 0
        ? <p className="d-none">{host === 'claude' ? t.emptyClaude : t.emptyCodex}</p>
        : data.roots.map((root) => <RootPanel key={root.id} root={root} t={t} />)}
      <p className="d-meta num" title={t.storedHint}>{t.stored(formatBytes(data.stored_bytes))}</p>
    </>
  );
}

/** /assets: whether this computer's own workflow files are backed up, and what was held back. */
export function WorkflowAssetsPage() {
  const t = useT().assets;
  const [search, setSearch] = useSearchParams();
  const host: AssetHost = search.get('host') === 'codex' ? 'codex' : 'claude';
  return (
    <div className="d-page d-assets">
      <nav className="d-faces" aria-label={t.hosts}>
        {HOSTS.map(([value, name]) => (
          <button key={value} type="button" className={cn('d-face', host === value && 'on')} aria-pressed={host === value}
            onClick={() => setSearch(withParam('host', value === 'claude' ? '' : value), { replace: true })}>{name}</button>
        ))}
      </nav>
      <HostPanel key={host} host={host} t={t} />
    </div>
  );
}
