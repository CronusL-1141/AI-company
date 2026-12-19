import { useState } from 'react';
import { RefreshCw, ScanLine } from 'lucide-react';
import { useQueryClient } from '@tanstack/react-query';
import { useUsageImports } from '@/api/usageTransfer';
import { Input } from '@/components/ui/input';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { FoldBox } from '@/components/desk/Fold';
import { clockTime } from '@/components/desk/deskModel';
import { PricingCatalogStatusLine } from '@/components/usage/PricingCatalogStatusLine';
import { PricingPlanCapacityPanel } from '@/components/usage/PricingPlanCapacityPanel';
import { UsageFaces } from '@/components/usage-overview/UsageFaces';
import { OtherNodesPlan } from '@/components/sync/OtherNodesPlan';
import { useT } from '@/i18n';
import { formatDateTimeSystemLocale } from '@/lib/datetime';
import {
  useCapturePricingAccount, useLabelPricingAccount, usePricingAccounts,
  usePricingMonitor, useUpdatePricingMonitor, type PricingAccount,
} from '@/api/accountUsage';
import { usePricingPlanCapacity } from '@/api/pricingPlanUsage';
import { monitorIntervalMilliseconds } from '@/lib/account-usage';
import { accountErrorMessage } from '@/lib/account-connection';

const time = (value: string) => formatDateTimeSystemLocale(value);

function MonitorSettingsPanel({ accountKey, externalBusy, onBusyChange }: {
  accountKey: string; externalBusy: boolean; onBusyChange: (busy: boolean) => void;
}) {
  const t = useT().accountUsage;
  const monitor = usePricingMonitor(accountKey);
  const update = useUpdatePricingMonitor();
  const [intervalDraft, setIntervalDraft] = useState<string | null>(null);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const state = monitor.data;
  const seconds = intervalDraft ?? (state ? String(state.settings.interval_ms / 1_000) : '');
  const interval = monitorIntervalMilliseconds(seconds);
  const busy = externalBusy || update.isPending;
  const statuses = {
    disabled: t.monitorDisabled, waiting: t.monitorWaiting, sampling: t.monitorSampling,
    error: t.monitorError, paused_account_changed: t.monitorAccountChanged,
  };

  async function save(enabled: boolean) {
    if (!state || (enabled && interval === null)) { setError(t.monitorIntervalError); return; }
    setError(''); setNotice(''); onBusyChange(true);
    try {
      await update.mutateAsync({ key: accountKey, settings: enabled
        ? { enabled: true, interval_ms: interval! }
        : { enabled: false } });
      setIntervalDraft(null);
      setNotice(enabled ? t.monitorSaved : t.monitorPaused);
    } catch (cause) {
      setError(accountErrorMessage(cause, t.connectionUnavailable, t.saveError));
    } finally { onBusyChange(false); }
  }

  return (
    <section className="d-block" aria-labelledby="account-monitor-heading">
      <h3 id="account-monitor-heading">{t.monitorTitle}</h3>
      {monitor.isLoading && <p role="status" className="d-none">{t.loading}</p>}
      {monitor.isError && <p role="alert" className="d-trouble inline">{accountErrorMessage(monitor.error, t.connectionUnavailable, t.saveError)}</p>}
      {state && <>
        <p className="d-meta">
          <span>{t.monitorConfiguration} <strong className="text-foreground">{state.settings.enabled ? t.monitorEnabled : t.monitorDisabled}</strong></span>
          <span>{t.monitorStatus} <strong className="text-foreground">{statuses[state.status]}</strong></span>
        </p>
        {!state.runtime_running && <p className="d-note">{t.monitorRuntimeStopped}</p>}
        <dl className="d-facts">
          <div><dt>{t.monitorLastStarted}</dt><dd>{state.last_started_at ? time(state.last_started_at) : t.unknown}</dd></div>
          <div><dt>{t.monitorLastFinished}</dt><dd>{state.last_finished_at ? time(state.last_finished_at) : t.unknown}</dd></div>
          <div><dt>{t.monitorLastSkipped}</dt><dd>{state.last_skipped_at ? time(state.last_skipped_at) : t.unknown}</dd></div>
          <div><dt>{t.monitorNextRun}</dt><dd>{state.next_run_at ? time(state.next_run_at) : t.unknown}</dd></div>
        </dl>
        {state.last_error && <p className="d-note">{state.last_error}</p>}
      </>}
      <form aria-label={t.monitorTitle} className="d-bar" onSubmit={(event) => { event.preventDefault(); void save(true); }}>
        <label className="grid gap-1 text-sm"><span className="sub">{t.monitorInterval}</span>
          <Input type="number" min={30} max={1800} step={1} value={seconds} className="w-44" disabled={!state || busy}
            onChange={(event) => { setIntervalDraft(event.target.value); setError(''); setNotice(''); }} required />
        </label>
        <button type="submit" className="d-btn solid self-end" disabled={!state || busy || interval === null}>
          {update.isPending ? t.saving : state?.settings.enabled && state.status !== 'paused_account_changed' ? t.monitorSaveInterval : t.monitorEnable}
        </button>
        {state?.settings.enabled && <button type="button" className="d-btn self-end" disabled={busy} onClick={() => { void save(false); }}>{t.monitorPause}</button>}
      </form>
      {error && <p role="alert" className="d-trouble inline">{error}</p>}
      {notice && <p role="status" className="sub">{notice}</p>}
      <FoldBox label={t.monitorHow}>
        <div className="d-list d-fold-body">
          {[t.monitorNotice, t.monitorSingleSource, t.monitorIdleGate].map((line) => <p key={line} className="d-list-item sub">{line}</p>)}
        </div>
      </FoldBox>
    </section>
  );
}

function AccountLabelForm({ account, externalBusy, onBusyChange }: {
  account: PricingAccount; externalBusy: boolean; onBusyChange: (busy: boolean) => void;
}) {
  const t = useT().accountUsage;
  const [label, setLabel] = useState(account.label);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const saveLabel = useLabelPricingAccount();
  const busy = externalBusy || saveLabel.isPending;
  return (
    <form aria-label={t.label} className="d-block" onSubmit={async (event) => {
      event.preventDefault(); setError(''); setNotice(''); onBusyChange(true);
      try {
        await saveLabel.mutateAsync({ key: account.account_key, label: label.trim() });
        setNotice(t.labelSaved);
      } catch (cause) { setError(accountErrorMessage(cause, t.connectionUnavailable, t.saveError)); }
      finally { onBusyChange(false); }
    }}>
      <div className="d-bar">
        <label className="grid min-w-48 flex-1 gap-1 text-sm">
          <span className="sub">{t.label}</span>
          <Input value={label} maxLength={80} onChange={(event) => setLabel(event.target.value)} disabled={busy} required />
        </label>
        <button className="d-btn self-end" type="submit" disabled={busy || !label.trim()}>{t.saveLabel}</button>
      </div>
      {error && <p role="alert" className="sub bad">{error}</p>}
      {notice && <p role="status" className="sub">{notice}</p>}
    </form>
  );
}

/**
 * /usage/accounts: the plan windows of a Codex account, what is left of each and how far it is
 * used. The face beside the usage by date: the same switch, bar and figures.
 */
export function AccountUsagePage() {
  const all = useT();
  const t = all.accountUsage;
  const client = useQueryClient();
  const accounts = usePricingAccounts();
  const { data: imports } = useUsageImports();
  const [selected, setSelected] = useState('');
  const [panelBusy, setPanelBusy] = useState(false);
  const [refreshed, setRefreshed] = useState<string | null>(null);
  const knownAccounts = accounts.data?.accounts ?? [];
  const preferredKey = selected || accounts.data?.current_account_key;
  const accountKey = knownAccounts.find((account) => account.account_key === preferredKey)?.account_key
    || knownAccounts[0]?.account_key || '';
  const detail = usePricingPlanCapacity(accountKey);
  const capture = useCapturePricingAccount();
  const busy = panelBusy || capture.isPending;
  const accountName = (account: PricingAccount) => `${account.label || t.unlabeled} (…${account.account_key.slice(-8)})`;
  // Says when it read; a read that fails says so in the account's own alert below.
  const refresh = async () => {
    setRefreshed(null);
    try {
      await client.invalidateQueries({ queryKey: ['account-usage'] }, { throwOnError: true });
      setRefreshed(new Date().toISOString());
    } catch (error) {
      console.warn('account usage reload failed', error);
    }
  };
  return (
    <div className="d-page d-usage">
      <div className="d-bar">
        <UsageFaces />
        {knownAccounts.length > 0 && (
          <Select value={accountKey} onValueChange={(value) => value && setSelected(value)} disabled={busy}>
            <SelectTrigger size="sm" aria-label={t.account}>
              <SelectValue>{(value: string) => {
                const account = knownAccounts.find(({ account_key }) => account_key === value);
                return account ? accountName(account) : value;
              }}</SelectValue>
            </SelectTrigger>
            <SelectContent>
              {knownAccounts.map((account) => <SelectItem key={account.account_key} value={account.account_key}>{accountName(account)}</SelectItem>)}
            </SelectContent>
          </Select>
        )}
        <span className="end d-meta">
          {refreshed && <span role="status">{t.refreshed(clockTime(refreshed))}</span>}
        </span>
        <button type="button" className="d-btn" disabled={busy || accounts.isFetching || detail.isFetching} onClick={() => void refresh()}>
          <RefreshCw className="d-ic" aria-hidden="true" />{t.refresh}
        </button>
        <button type="button" className="d-btn solid" disabled={busy} onClick={() => {
          capture.mutate(undefined, { onSuccess: () => setSelected('') });
        }}><ScanLine className="d-ic" aria-hidden="true" />{capture.isPending ? t.capturing : t.capture}</button>
      </div>
      {Boolean(accountKey) && <p className="d-meta d-basis">
        <span>{t.planWindowOnly}</span>
        {Boolean(imports?.length) && <span>{t.planThisComputer}</span>}
      </p>}
      {capture.isError && <p role="alert" className="d-trouble inline">{accountErrorMessage(capture.error, t.connectionUnavailable, t.saveError)}</p>}
      {capture.isSuccess && <p role="status" className="d-none">{t.captured}</p>}
      {(accounts.isError || detail.isError) && <p role="alert" className="d-trouble inline">{accountErrorMessage(accounts.error || detail.error, t.connectionUnavailable, t.saveError)}</p>}
      {accounts.isLoading && <p role="status" className="d-none">{t.loading}</p>}
      {accounts.data?.accounts.length === 0 && <p className="d-panel d-none">{t.noAccounts}</p>}
      {detail.isLoading && Boolean(accountKey) && <p role="status" className="d-none">{t.loading}</p>}
      {Boolean(accountKey) && <PricingPlanCapacityPanel accountKey={accountKey} />}
      <OtherNodesPlan />
      {Boolean(accountKey) && (
        <section className="d-panel" aria-label={t.accountSettings}>
          <FoldBox label={t.accountSettings}>
            <div className="grid gap-5 d-fold-body">
              {detail.data && <AccountLabelForm key={detail.data.account.account_key} account={detail.data.account} externalBusy={busy} onBusyChange={setPanelBusy} />}
              <MonitorSettingsPanel key={'monitor-' + accountKey} accountKey={accountKey} externalBusy={busy} onBusyChange={setPanelBusy} />
              <PricingCatalogStatusLine accountCatalog={detail.data?.price_catalog} />
            </div>
          </FoldBox>
        </section>
      )}
    </div>
  );
}
