import {
  launchStatuses, useSessionLaunchSettings, useSetSessionLaunchSettings, type LaunchMethod,
} from '@/api/sessionLaunch';
import { Badge } from '@/components/ui/badge';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Switch } from '@/components/ui/switch';
import { useT } from '@/i18n';
import { LaunchHistory } from '@/components/session-launch/LaunchHistory';
import { launchError, launchReason } from '@/components/session-launch/launchText';

const methods: LaunchMethod[] = ['orca', 'terminal', 'manual'];

export function SessionLaunchCard() {
  const t = useT();
  const text = t.sessionLaunch;
  const settings = useSessionLaunchSettings();
  const update = useSetSessionLaunchSettings();
  const data = settings.data;
  const counts = launchStatuses.map((status) => ({ status, count: data?.counts_24h[status] ?? 0 }));
  return (
    <Card>
      <CardHeader>
        <CardTitle>{text.open}</CardTitle>
        <CardDescription className="max-w-prose">{text.settingsDescription}</CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {settings.isPending && <p role="status" className="text-sm text-muted-foreground">{t.common.loading}</p>}
        {settings.error && <p role="alert" className="text-sm text-destructive-ink">{launchError(text, settings.error)}</p>}
        {data && <>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="min-w-0 space-y-1">
              <div className="flex flex-wrap items-center gap-2">
                <span id="session-launch-agent-label" className="text-sm font-medium">{text.agentEnabled}</span>
                <Badge variant={data.available ? 'secondary' : 'outline'}>{data.available ? text.available : text.unavailable}</Badge>
              </div>
              {!data.available && data.reason && (
                <p className="break-words text-sm text-muted-foreground">{launchReason(text, data.reason)}</p>
              )}
            </div>
            <Switch
              aria-labelledby="session-launch-agent-label"
              checked={data.agent_enabled}
              disabled={!data.available || update.isPending}
              onCheckedChange={(checked) => update.mutate(checked)}
            />
          </div>
          {update.error && <p role="alert" className="text-sm text-destructive-ink">{launchError(text, update.error)}</p>}
          {data.available && <dl className="grid gap-2 rounded-lg border px-3 py-2 text-xs sm:grid-cols-3">
            {methods.map((method) => {
              const reason = data.methods[method];
              const methodReason = reason === 'platform_unsupported' ? 'method_unsupported' : reason;
              return (
                <div className="min-w-0 space-y-1" key={method}>
                  <dt className="font-medium">{text.methods[method]}</dt>
                  <dd className="break-words text-muted-foreground">{methodReason ? launchReason(text, methodReason) : text.available}</dd>
                </div>
              );
            })}
          </dl>}
          <div role="group" aria-label={text.lastDay} className="space-y-2 border-t pt-4">
            <h3 className="text-sm font-medium">{text.lastDay} <span className="ml-1 tabular-nums">{counts.reduce((total, row) => total + row.count, 0)}</span></h3>
            <dl className="grid grid-cols-2 gap-2 text-sm sm:grid-cols-3 lg:grid-cols-6">
              {counts.map(({ status, count }) => (
                <div className="flex items-baseline justify-between gap-1 rounded-md bg-muted/50 px-2 py-1.5" key={status}>
                  <dt className="text-xs text-muted-foreground">{text.status[status]}</dt>
                  <dd className="font-medium tabular-nums">{count}</dd>
                </div>
              ))}
            </dl>
          </div>
        </>}
        <LaunchHistory onRefresh={settings.refetch} />
      </CardContent>
    </Card>
  );
}
