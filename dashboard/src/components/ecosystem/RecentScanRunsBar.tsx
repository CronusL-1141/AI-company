import { useState } from 'react';
import { FoldToggle } from '@/components/desk/Fold';
import { useEcosystemRecentScanRuns, type EcosystemScanRun } from '@/api/ecosystem';
import { useT, type Translations } from '@/i18n';
import { formatDateTimeCompact, serverTimeMs } from '@/lib/datetime';
import { cn } from '@/lib/utils';

type Texts = Translations['ecosystem'];

const STATUS_TONE: Record<string, string> = { failed: 'bad', running: 'warn' };

/** How long a scan took, or has taken so far. */
function duration(run: EcosystemScanRun, t: Texts): string | null {
  const ms = (run.completed_at ? serverTimeMs(run.completed_at) : Date.now()) - serverTimeMs(run.started_at);
  if (Number.isNaN(ms) || ms < 0) return null;
  const seconds = Math.floor(ms / 1000);
  if (seconds < 60) return t.seconds(seconds);
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return t.minutes(minutes, seconds % 60);
  return t.hours(Math.floor(minutes / 60), minutes % 60);
}

function ScanLine({ run, t }: { run: EcosystemScanRun; t: Texts }) {
  const changed = run.metadata_changed_count ?? 0;
  return (
    <span className="d-meta num">
      <time dateTime={run.started_at}>{formatDateTimeCompact(run.started_at)}</time>
      <span className={cn(STATUS_TONE[run.status])}>{t.scanStatus[run.status] ?? run.status}</span>
      <span>{t.strategy[run.scan_type] ?? run.scan_type}</span>
      {duration(run, t) && <span>{duration(run, t)}</span>}
      <span>{t.added(run.repos_added)}</span>
      <span title={t.changedHint}>{t.updated(run.repos_updated)}</span>
      {changed > 0 && <span className="warn" title={t.changedHint}>{t.changed(changed)}</span>}
    </span>
  );
}

/** The ecosystem's latest scan in a line; the four before it folded under it. */
export function RecentScanRunsBar() {
  const t = useT().ecosystem;
  const { data, isLoading } = useEcosystemRecentScanRuns(5);
  const [open, setOpen] = useState(false);
  if (isLoading) return null;
  const runs = data?.data ?? [];
  if (runs.length === 0) return <p className="d-meta">{t.latestScan} · {t.noScans}</p>;
  const [latest, ...rest] = runs;
  return (
    <div className="d-scans">
      <p className="d-meta"><span className="sub">{t.latestScan}</span><ScanLine run={latest} t={t} /></p>
      {rest.length > 0 && <FoldToggle open={open} onToggle={() => setOpen(!open)}>{t.earlierScans(rest.length)}</FoldToggle>}
      {open && <ul className="d-scans-rest">{rest.map((run) => <li key={run.id}><ScanLine run={run} t={t} /></li>)}</ul>}
    </div>
  );
}
