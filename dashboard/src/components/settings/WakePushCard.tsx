import { useSetWakePush, useWakePush } from '@/api/wakePush';
import type { WakeHost, WakePushHost } from '@/api/wakePush';
import { Badge } from '@/components/ui/badge';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Label } from '@/components/ui/label';
import { Switch } from '@/components/ui/switch';
import { useT } from '@/i18n';

type Texts = ReturnType<typeof useT>['wakePush'];

const HOSTS: WakeHost[] = ['claude-code', 'codex'];
const DIAGNOSTICS = '/api/channels/wake-deliveries';

/** What the host's line says under its switch: why it cannot run, or what it did in the last day. */
function statusLine(host: WakePushHost, t: Texts): string {
  if (!host.available) return t.unavailable(t.reasons[host.unavailable_reason] ?? host.unavailable_reason);
  if (!host.enabled) return t.off;
  return t.attempts(host.attempts_24h);
}

function HostRow({ host, status, t }: { host: WakeHost; status: WakePushHost; t: Texts }) {
  const update = useSetWakePush();
  const labelId = `wake-push-${host}`;
  return (
    <div className="flex items-start justify-between gap-4" data-testid={labelId}>
      <div className="space-y-1">
        <div className="flex items-center gap-2">
          <Label id={labelId}>{t.hostTitle[host]}</Label>
          {status.live && status.health === 'degraded' && <Badge variant="destructive">{t.degraded}</Badge>}
        </div>
        <p className="text-xs text-muted-foreground">{t.hostDesc[host]}</p>
        <p className="text-xs" data-testid={`${labelId}-status`}>{statusLine(status, t)}</p>
        {update.isError && <p role="alert" className="text-xs text-destructive-ink">{t.saveFailed}</p>}
      </div>
      <Switch
        aria-labelledby={labelId}
        checked={status.available && status.enabled}
        disabled={!status.available || update.isPending}
        onCheckedChange={(checked: boolean) => update.mutate({ host, enabled: checked })}
      />
    </div>
  );
}

/** The two wake push switches (by target host), with availability, the last day and health. */
export function WakePushCard() {
  const t = useT().wakePush;
  const query = useWakePush();
  return (
    <Card>
      <CardHeader>
        <CardTitle>{t.title}</CardTitle>
        <CardDescription>{t.desc}</CardDescription>
      </CardHeader>
      <CardContent className="space-y-6">
        {query.isError && <p role="alert" className="text-sm text-destructive-ink">{t.loadFailed}</p>}
        {query.data && HOSTS.map((host) => (
          <HostRow key={host} host={host} status={query.data.hosts[host]} t={t} />
        ))}
        {query.data && (
          <p className="text-xs text-muted-foreground">
            {t.diagnostics}{' '}
            <a className="underline" href={DIAGNOSTICS} target="_blank" rel="noreferrer">{DIAGNOSTICS}</a>
          </p>
        )}
      </CardContent>
    </Card>
  );
}
