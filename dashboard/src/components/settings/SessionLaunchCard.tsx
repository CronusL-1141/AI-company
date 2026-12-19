import { useState } from 'react';
import {
  launchStatuses, useSessionLaunchSettings, useSetSessionLaunchSettings, type LaunchMethod,
} from '@/api/sessionLaunch';
import { FoldBox, FoldToggle } from '@/components/desk/Fold';
import { Switch } from '@/components/ui/switch';
import { useT } from '@/i18n';
import { cn } from '@/lib/utils';
import { LaunchHistory } from '@/components/session-launch/LaunchHistory';
import { launchError, launchReason } from '@/components/session-launch/launchText';

const methods: LaunchMethod[] = ['orca', 'terminal', 'manual'];

/** Whether agents may open sessions, by which ways they can, the last day's launches, and the record folded. */
export function SessionLaunchCard() {
  const t = useT();
  const text = t.sessionLaunch;
  const settings = useSessionLaunchSettings();
  const update = useSetSessionLaunchSettings();
  const [historyOpen, setHistoryOpen] = useState(false);
  const data = settings.data;
  const counts = launchStatuses.map((status) => ({ status, count: data?.counts_24h[status] ?? 0 }));
  return (
    <section className="d-panel" aria-labelledby="session-launch-title">
      <h2 id="session-launch-title" className="d-head">{text.open}</h2>
      {settings.isPending && <p role="status" className="d-none">{t.common.loading}</p>}
      {settings.error && <p role="alert" className="d-none bad">{launchError(text, settings.error)}</p>}
      {data && (
        <div className="d-setrows">
          <div className="d-setrow">
            <div className="what">
              <strong id="session-launch-agent-label">{text.agentEnabled}</strong>
              {!data.available && data.reason && <span className="sub">{launchReason(text, data.reason)}</span>}
              {data.available && (
                <span className="d-meta sub">
                  {methods.map((method) => {
                    const reason = data.methods[method];
                    const methodReason = reason === 'platform_unsupported' ? 'method_unsupported' : reason;
                    const said = methodReason ? launchReason(text, methodReason) : text.available;
                    // A reason that names its way already says which way it is.
                    return <span key={method}>{said.startsWith(text.methods[method]) ? said : `${text.methods[method]} ${said}`}</span>;
                  })}
                </span>
              )}
              {update.error && <span role="alert" className="sub bad">{launchError(text, update.error)}</span>}
            </div>
            <div className="how">
              <span className={cn('d-tag', data.available ? 'ok' : 'mute')}>{data.available ? text.available : text.unavailable}</span>
              <Switch
                aria-labelledby="session-launch-agent-label"
                checked={data.agent_enabled}
                disabled={!data.available || update.isPending}
                onCheckedChange={(checked) => update.mutate(checked)}
              />
            </div>
          </div>
          <div className="d-setrow" role="group" aria-label={text.lastDay}>
            <div className="what">
              <strong>{text.lastDay} <span className="num">{counts.reduce((total, row) => total + row.count, 0)}</span></strong>
              <span className="d-meta sub num">
                {counts.map(({ status, count }) => <span key={status}>{text.status[status]} {count}</span>)}
              </span>
            </div>
          </div>
        </div>
      )}
      <FoldToggle open={historyOpen} onToggle={() => setHistoryOpen(!historyOpen)}>{text.historyTitle}</FoldToggle>
      {historyOpen && <LaunchHistory onRefresh={settings.refetch} />}
      <FoldBox label={t.settings.howItWorks}><p className="sub d-fold-body">{text.settingsDescription}</p></FoldBox>
    </section>
  );
}
