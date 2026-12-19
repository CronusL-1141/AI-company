import { useDesktopSettings, type DesktopStatus } from '@/api/desktop';
import { DesktopHostForm } from '@/components/settings/DesktopHostForm';
import { DesktopUpdates } from '@/components/settings/DesktopUpdates';
import { ResidentSettings } from '@/components/settings/ResidentSettings';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { useT } from '@/i18n';

function BuildStatus({ desktop }: { desktop: DesktopStatus }) {
  const t = useT().desktopSettings;
  const differentBuild = desktop.build_id && desktop.running_build && desktop.build_id !== desktop.running_build;
  return (
    <div className="space-y-3 rounded-lg bg-muted/50 p-3 sm:p-4">
      <dl className="grid gap-3 sm:grid-cols-2">
        <div className="min-w-0">
          <dt className="text-xs text-muted-foreground">{t.installedBuild}</dt>
          <dd className="mt-0.5 break-all font-mono">{desktop.build_id || t.unknownBuild}</dd>
        </div>
        <div className="min-w-0">
          <dt className="text-xs text-muted-foreground">{t.runningBuild}</dt>
          <dd className="mt-0.5 break-all font-mono">{desktop.running_build || t.noRunningBuild}</dd>
        </div>
        {desktop.command && (
          <div className="min-w-0">
            <dt className="text-xs text-muted-foreground">{t.packageCommand}</dt>
            <dd className="mt-0.5 break-all font-mono text-xs">{desktop.command}</dd>
          </div>
        )}
        {desktop.cli && (
          <div className="min-w-0">
            <dt className="text-xs text-muted-foreground">{t.terminalCommand}</dt>
            <dd className="mt-0.5 break-all font-mono text-xs">{desktop.cli}</dd>
          </div>
        )}
      </dl>
      {differentBuild && <p className="text-xs font-medium">{t.differentBuild}</p>}
      {desktop.message && <p className="break-words text-xs text-muted-foreground">{desktop.message}</p>}
    </div>
  );
}

export function DesktopSettingsCard() {
  const t = useT().desktopSettings;
  const desktop = useDesktopSettings();
  const resident = desktop.data?.installed ? desktop.data.resident : undefined;
  const diagnosis = desktop.data?.installed === false && desktop.data.message;
  const error = desktop.isError && !resident ? t.loadFailed : diagnosis;
  if (!error && !desktop.data?.installed) return null;

  return (
    <Card className="mb-6" role="region" aria-labelledby="desktop-settings-title">
      <CardHeader>
        <CardTitle id="desktop-settings-title" role="heading" aria-level={2}>{t.title}</CardTitle>
        <CardDescription>{t.description}</CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {error && (
          <div className="flex flex-wrap items-center gap-2">
            <p role="alert" className="min-w-0 break-words text-destructive-ink">{error}</p>
            <Button type="button" variant="outline" onClick={() => void desktop.refetch()}
              disabled={desktop.isFetching}>{t.retry}</Button>
          </div>
        )}
        {desktop.data?.installed && (
          <>
            <BuildStatus desktop={desktop.data} />
            <DesktopUpdates target={desktop.data.target} />
            {resident && (
              <ResidentSettings resident={resident} fetching={desktop.isFetching} readFailed={desktop.isError}
                refresh={async () => {
                  const result = await desktop.refetch({ cancelRefetch: false });
                  return result.isSuccess && result.data?.installed ? result.data.resident : undefined;
                }} />
            )}
            <DesktopHostForm hosts={desktop.data.hosts}
              unavailable={desktop.isFetching || desktop.isError} />
          </>
        )}
      </CardContent>
    </Card>
  );
}
