import { useEffect, useRef, useState } from 'react';
import { ApiConnectionError } from '@/api/client';
import { desktopSettingsConflict, useSetDesktopResident, type DesktopResidentStatus } from '@/api/desktop';
import { Button } from '@/components/ui/button';
import { Switch } from '@/components/ui/switch';
import { useT } from '@/i18n';

type Text = ReturnType<typeof useT>['desktopSettings']['resident'];
type ReadResident = () => Promise<DesktopResidentStatus | undefined>;
type ChangeProblem = { kind: 'unconfirmed' } | { kind: 'rejected'; error: unknown };

const READBACK_DELAYS_MS = [0, 500, 1_000, 2_000, 4_000];

function residentDiagnosis(resident: DesktopResidentStatus, t: Text) {
  if (!resident.available) {
    const reasons: Record<string, string> = t.unavailableReasons;
    return Object.hasOwn(reasons, resident.reason) ? reasons[resident.reason] : t.unavailable;
  }
  if (!resident.running && (resident.enabled || resident.registered)) {
    return resident.paused ? t.paused : t.notRunning;
  }
}

async function readAfterChange(enabled: boolean, refresh: ReadResident, signal: AbortSignal) {
  for (const delay of READBACK_DELAYS_MS) {
    if (delay) await new Promise<void>((resolve) => setTimeout(resolve, delay));
    if (signal.aborted) return;
    const status = await refresh();
    if (status && (!status.available || status.enabled === enabled)) return status;
  }
}

interface Props {
  resident: DesktopResidentStatus;
  fetching: boolean;
  readFailed: boolean;
  refresh: ReadResident;
}

export function ResidentSettings({ resident, fetching, readFailed, refresh }: Props) {
  const t = useT().desktopSettings.resident;
  const update = useSetDesktopResident();
  const [checking, setChecking] = useState(false);
  const [problem, setProblem] = useState<ChangeProblem>();
  const operation = useRef<AbortController | null>(null);
  useEffect(() => () => operation.current?.abort(), []);

  const canChange = resident.available && !fetching && !readFailed && !checking && !problem;
  let message;
  if (!checking) {
    if (problem?.kind === 'rejected') message = desktopSettingsConflict(problem.error) || t.changeFailed;
    else if (problem?.kind === 'unconfirmed') message = t.unconfirmed;
    else if (readFailed) message = t.readFailed;
    else message = residentDiagnosis(resident, t);
  }
  const alert = Boolean(problem || readFailed);

  async function changePreference(enabled: boolean) {
    if (!canChange || enabled === resident.enabled || operation.current) return;
    const controller = new AbortController();
    operation.current = controller;
    setChecking(true);
    try {
      // A handoff may replace the API before it responds. Check the preference after either outcome.
      const rejection = await update.mutateAsync(enabled).then(
        () => undefined,
        (error: unknown) => ({ error }),
      );
      if (controller.signal.aborted) return;
      if (rejection && !(rejection.error instanceof ApiConnectionError)) {
        setProblem({ kind: 'rejected', error: rejection.error });
        return;
      }
      if (!await readAfterChange(enabled, refresh, controller.signal) && !controller.signal.aborted) {
        setProblem({ kind: 'unconfirmed' });
      }
    } finally {
      operation.current = null;
      if (!controller.signal.aborted) setChecking(false);
    }
  }

  async function refreshStatus() {
    if (await refresh()) setProblem(undefined);
  }

  return (
    <section className="border-b pb-4" aria-labelledby="desktop-resident-label" aria-busy={checking || undefined}>
      <div className="flex items-center justify-between gap-4">
        <h3 id="desktop-resident-label" className="text-sm font-medium">{t.label}</h3>
        <Switch aria-labelledby="desktop-resident-label"
          aria-describedby={message ? 'desktop-resident-status' : undefined}
          checked={resident.enabled} disabled={!canChange}
          onCheckedChange={(enabled) => void changePreference(enabled)} />
      </div>
      {message && (
        <div className="mt-2 flex flex-wrap items-center justify-between gap-2">
          <p id="desktop-resident-status" role={alert ? 'alert' : 'status'}
            className={`min-w-0 break-words text-sm ${alert ? 'text-destructive-ink' : 'text-muted-foreground'}`}>{message}</p>
          <Button type="button" variant="outline" size="sm" disabled={fetching}
            onClick={() => void refreshStatus()}>{t.refresh}</Button>
        </div>
      )}
    </section>
  );
}
