import { ApiConnectionError } from '@/api/client';
import { desktopSettingsConflict, useSetDesktopResident, type DesktopResidentStatus } from '@/api/desktop';
import { Button } from '@/components/ui/button';
import { Switch } from '@/components/ui/switch';
import { useT } from '@/i18n';

type Text = ReturnType<typeof useT>['desktopSettings']['resident'];

function serviceStatus(resident: DesktopResidentStatus, t: Text) {
  if (resident.running) return t.running;
  if (resident.paused) return t.paused;
  if (resident.registered) return t.registered;
  if (!resident.available) return t.unavailable;
  return resident.enabled ? t.unregistered : t.onDemand;
}

interface Props {
  resident: DesktopResidentStatus;
  fetching: boolean;
  readFailed: boolean;
  refresh: () => Promise<boolean>;
}

export function ResidentSettings({ resident, fetching, readFailed, refresh }: Props) {
  const t = useT().desktopSettings.resident;
  const update = useSetDesktopResident();
  const busy = fetching || update.isPending;
  const verify = update.isSuccess || update.isError;
  const canChange = resident.available && !busy && !readFailed && !verify;
  const managerUnavailable = !resident.available && resident.reason === 'manager_unavailable';
  let diagnosis;
  if (managerUnavailable) diagnosis = t.managerUnavailable;
  else if (!resident.available) diagnosis = resident.message || resident.reason;
  else if (!resident.running && (resident.enabled || resident.paused || resident.registered)) {
    diagnosis = resident.message;
  }

  const connectionLost = update.error instanceof ApiConnectionError;
  const failure = connectionLost ? t.unconfirmed : desktopSettingsConflict(update.error) || t.changeFailed;
  const refreshHint = update.isSuccess || connectionLost ? t.verifyAfterDisconnect : t.verifyBeforeRetry;

  async function refreshStatus() {
    if (await refresh()) update.reset();
  }

  return (
    <section className="space-y-3 border-b pb-4" aria-labelledby="desktop-resident-label">
      <div className="flex items-start justify-between gap-4">
        <div className="min-w-0 space-y-1">
          <h3 id="desktop-resident-label" className="text-sm font-medium">{t.label}</h3>
          <p id="desktop-resident-description" className="max-w-prose text-sm text-muted-foreground">
            {t.description}
          </p>
        </div>
        <Switch aria-labelledby="desktop-resident-label" aria-describedby="desktop-resident-description"
          checked={resident.enabled} disabled={!canChange}
          onCheckedChange={(enabled) => {
            if (canChange && enabled !== resident.enabled) update.mutate(enabled);
          }} />
      </div>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="min-w-0 space-y-1" aria-live="polite">
          {(verify || readFailed) && <p className="text-xs text-muted-foreground">{t.lastReported}</p>}
          <p className="text-sm font-medium">{serviceStatus(resident, t)}</p>
          {diagnosis && <p className="break-words text-sm text-muted-foreground">{diagnosis}</p>}
        </div>
        <Button type="button" variant="outline" size="sm" disabled={busy}
          onClick={() => void refreshStatus()}>{t.refresh}</Button>
      </div>
      {update.isPending && <p className="text-sm text-muted-foreground" role="status">{t.sending}</p>}
      {verify && (
        <div role={update.isError ? 'alert' : 'status'} className="space-y-1 rounded-md bg-muted px-2.5 py-2 text-sm">
          {update.isError ? (
            <p className="break-words text-destructive">{failure}</p>
          ) : (
            <p className="break-words">{update.data?.message || t.accepted}</p>
          )}
          <p>{refreshHint}</p>
        </div>
      )}
    </section>
  );
}
