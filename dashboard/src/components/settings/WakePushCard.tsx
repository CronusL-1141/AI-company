import { useSetWakePush, useWakePush } from '@/api/wakePush';
import type { WakeHost, WakePushHost } from '@/api/wakePush';
import { FoldBox } from '@/components/desk/Fold';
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
    <div className="d-setrow" data-testid={labelId}>
      <div className="what">
        <strong id={labelId}>{t.hostTitle[host]}</strong>
        <span className="sub" data-testid={`${labelId}-status`}>
          {statusLine(status, t)}
          {status.live && status.health === 'degraded' && <span className="bad"> {t.degraded}</span>}
        </span>
        {update.isError && <span role="alert" className="sub bad">{t.saveFailed}</span>}
      </div>
      <div className="how">
        <Switch
          aria-labelledby={labelId}
          checked={status.available && status.enabled}
          disabled={!status.available || update.isPending}
          onCheckedChange={(checked: boolean) => update.mutate({ host, enabled: checked })}
        />
      </div>
    </div>
  );
}

/** The two wake push switches (by target host), with availability, the last day and health; how it works folded. */
export function WakePushCard() {
  const t = useT().wakePush;
  const query = useWakePush();
  return (
    <section className="d-panel" aria-labelledby="wake-push-title">
      <h2 id="wake-push-title" className="d-head">{t.title}</h2>
      {query.isError && <p role="alert" className="d-none bad">{t.loadFailed}</p>}
      {query.data && (
        <div className="d-setrows">
          {HOSTS.map((host) => <HostRow key={host} host={host} status={query.data.hosts[host]} t={t} />)}
        </div>
      )}
      {query.data && (
        <FoldBox label={t.howItWorks}>
          <div className="d-list d-fold-body">
            <p className="d-list-item sub">{t.desc}</p>
            {HOSTS.map((host) => <p key={host} className="d-list-item sub"><strong>{t.hostTitle[host]}</strong>{t.hostDesc[host]}</p>)}
            <p className="d-list-item sub">
              {t.diagnostics}{' '}
              <a className="underline" href={DIAGNOSTICS} target="_blank" rel="noreferrer">{DIAGNOSTICS}</a>
            </p>
          </div>
        </FoldBox>
      )}
    </section>
  );
}
