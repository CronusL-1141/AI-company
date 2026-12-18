import { useRef } from 'react';
import { useCheckDesktopUpdates, type DesktopReleaseStatus } from '@/api/desktop';
import { Button } from '@/components/ui/button';
import { desktopRelease, type DesktopDownload } from '@/components/settings/desktopRelease';
import { useT } from '@/i18n';

type Text = ReturnType<typeof useT>['desktopSettings']['updates'];
const LINK_STYLE = 'inline-flex min-h-8 items-center rounded-sm text-primary underline underline-offset-4 focus-visible:outline-2 focus-visible:outline-offset-2';

function DownloadList({ downloads, label, t }: { downloads: DesktopDownload[]; label: string; t: Text }) {
  if (!downloads.length) return null;
  return (
    <div className="space-y-1">
      <h4 className="text-sm font-medium">{label}</h4>
      <ul className="grid gap-x-4 sm:grid-cols-2">
        {downloads.map(({ platform, url }) => (
          <li key={platform}>
            <a className={LINK_STYLE} href={url} target="_blank" rel="noopener noreferrer">
              {t.platforms[platform]}
            </a>
          </li>
        ))}
      </ul>
    </div>
  );
}

function resultMessage(result: DesktopReleaseStatus, version: string | undefined, t: Text) {
  if (!version) return t.failed;
  if (result.stale) return t.stale(version);
  if (result.status === 'update_available') return t.available(version);
  if (result.status === 'up_to_date') return t.upToDate;
  if (result.status === 'ahead') return t.ahead(version);
  return t.failed;
}

function ReleaseResult({ result, target, t }: { result: DesktopReleaseStatus; target?: string | null; t: Text }) {
  const release = desktopRelease(result, target);
  const downloads = release?.downloads ?? [];
  const matching = downloads.filter(({ matches }) => matches);
  const manualUpdate = result.status === 'update_available' && !result.stale && release;
  return (
    <div className="space-y-2 rounded-lg bg-muted/50 p-3 sm:p-4">
      <p role="status" className="break-words font-medium">{resultMessage(result, release?.version, t)}</p>
      <p className="break-words text-muted-foreground">{t.runningVersion(result.current_version)}</p>
      {manualUpdate && (
        <p className="max-w-prose text-muted-foreground">{t.manualUpdate}</p>
      )}
      {release?.notes && (
        <a className={LINK_STYLE} href={release.notes} target="_blank" rel="noopener noreferrer">{t.notes}</a>
      )}
      {manualUpdate && !downloads.length && <p className="text-muted-foreground">{t.noDownloads}</p>}
      {downloads.length > 0 && (
        <div className="space-y-3 border-t pt-3">
          {!matching.length && <p className="text-muted-foreground">{t.noMatch}</p>}
          <DownloadList downloads={matching} label={t.thisInstallation} t={t} />
          <DownloadList downloads={downloads.filter(({ matches }) => !matches)}
            label={matching.length ? t.otherDownloads : t.allDownloads} t={t} />
          <div className="max-w-prose space-y-1 text-xs text-muted-foreground">
            <p>{t.signature}</p>
            <p>{t.linux}</p>
          </div>
        </div>
      )}
    </div>
  );
}

export function DesktopUpdates({ target }: { target?: string | null }) {
  const t = useT().desktopSettings.updates;
  const update = useCheckDesktopUpdates();
  const checking = useRef(false);

  function check() {
    if (checking.current) return;
    checking.current = true;
    update.mutate(undefined, { onSettled: () => { checking.current = false; } });
  }

  return (
    <section className="space-y-3 border-b pb-4" aria-labelledby="desktop-updates-label">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 id="desktop-updates-label" className="text-sm font-medium">{t.label}</h3>
        <Button type="button" variant="outline" size="sm" onClick={check} disabled={update.isPending}>
          {t.check}
        </Button>
      </div>
      {update.isPending && <p role="status" className="text-muted-foreground">{t.checking}</p>}
      {update.isError && <p role="status" className="text-destructive-ink">{t.failed}</p>}
      {update.isSuccess && update.data === null && (
        <p role="status" className="text-muted-foreground">{t.oldApi}</p>
      )}
      {update.data && <ReleaseResult result={update.data} target={target} t={t} />}
    </section>
  );
}
