import { useState } from 'react';
import { Copy } from 'lucide-react';
import type { SessionLaunchDetail } from '@/api/sessionLaunch';
import { Button } from '@/components/ui/button';
import { useT } from '@/i18n';
import { LaunchStatusBadge } from './LaunchStatus';
import { launchReason } from './launchText';

function ManualCommand({ command }: { command: string }) {
  const t = useT().sessionLaunch;
  const [copyStatus, setCopyStatus] = useState<'ready' | 'copied' | 'failed'>('ready');

  async function copy() {
    try {
      await navigator.clipboard.writeText(command);
      setCopyStatus('copied');
    } catch {
      setCopyStatus('failed');
    }
  }

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-sm font-medium">{t.manualCommand}</p>
        <Button type="button" variant="outline" size="sm" onClick={() => void copy()}>
          <Copy aria-hidden="true" />
          {copyStatus === 'copied' ? t.copied : t.copyCommand}
        </Button>
      </div>
      <pre className="rounded-md bg-muted px-3 py-2 text-xs whitespace-pre-wrap break-all">{command}</pre>
      {copyStatus === 'failed' && <p role="alert" className="text-xs text-destructive-ink">{t.copyFailed}</p>}
    </div>
  );
}

export function LaunchResult({ launch }: { launch: SessionLaunchDetail }) {
  const t = useT().sessionLaunch;
  const failure = launch.status === 'failed' && launch.reason ? launchReason(t, launch.reason) : '';
  const message = launch.notice || failure || t.result[launch.status];
  return (
    <div className="min-w-0 space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <LaunchStatusBadge status={launch.status} />
        {launch.actual_where && <span className="text-xs text-muted-foreground">{t.methods[launch.actual_where]}</span>}
      </div>
      <div className="space-y-1 text-sm" role="status">
        {launch.status === 'opened' && launch.notice && <p>{t.waitingForArrival}</p>}
        <p className="break-words">{message}</p>
      </div>
      {launch.manual_command && <ManualCommand key={launch.manual_command} command={launch.manual_command} />}
    </div>
  );
}
