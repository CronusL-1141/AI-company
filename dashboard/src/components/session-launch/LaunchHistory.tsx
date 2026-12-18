import { useState } from 'react';
import {
  launchStatuses, useSessionLaunchDetail, useSessionLaunchHistory, type LaunchStatus, type SessionLaunch,
} from '@/api/sessionLaunch';
import { Button } from '@/components/ui/button';
import {
  Dialog, DialogClose, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, DialogTrigger,
} from '@/components/ui/dialog';
import { useT } from '@/i18n';
import { formatDateTime } from '@/lib/datetime';
import { LaunchResult } from './LaunchResult';
import { LaunchStatusBadge } from './LaunchStatus';
import { launchError, launchSource } from './launchText';

function HistoryDetail({ id }: { id: string }) {
  const t = useT();
  const text = t.sessionLaunch;
  const detail = useSessionLaunchDetail(id);

  if (detail.error) return <p role="alert" className="text-sm text-destructive-ink">{launchError(text, detail.error)}</p>;
  if (!detail.data) return <p role="status" className="text-sm text-muted-foreground">{t.common.loading}</p>;

  const launch = detail.data;
  return (
    <div className="min-w-0 space-y-4">
      <LaunchResult launch={launch} />
      <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-2 text-sm">
        <dt className="text-muted-foreground">{text.host}</dt>
        <dd>{text.hosts[launch.host]}</dd>
        <dt className="text-muted-foreground">{text.source}</dt>
        <dd className="break-all">{launchSource(text, launch)}</dd>
        <dt className="text-muted-foreground">{text.cwd}</dt>
        <dd className="break-all font-mono text-xs">{launch.cwd}</dd>
        {launch.task_id && <>
          <dt className="text-muted-foreground">{text.task}</dt>
          <dd className="break-all font-mono text-xs">{launch.task_id}</dd>
        </>}
        {launch.session_id && launch.status === 'arrived' && <>
          <dt className="text-muted-foreground">{text.session}</dt>
          <dd className="break-all font-mono text-xs">{launch.session_id}</dd>
        </>}
      </dl>
      <div className="space-y-2">
        <p className="text-sm font-medium">{text.prompt}</p>
        <pre className="rounded-md border bg-muted/40 p-3 font-sans text-sm whitespace-pre-wrap break-words">{launch.prompt}</pre>
      </div>
    </div>
  );
}

function HistoryRow({ launch }: { launch: SessionLaunch }) {
  const text = useT().sessionLaunch;
  const [open, setOpen] = useState(false);
  const shortId = launch.id.slice(0, 8);
  return (
    <li>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogTrigger render={
          <button
            type="button"
            aria-label={`${text.viewRecord(shortId)}, ${text.hosts[launch.host]}, ${text.status[launch.status]}`}
            className="flex w-full cursor-pointer flex-wrap items-center justify-between gap-2 px-3 py-3 text-left hover:bg-muted/50 focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-ring sm:gap-4"
          />
        }>
          <div className="flex min-w-0 flex-1 flex-wrap items-baseline gap-x-3 gap-y-1">
            <span className="text-sm font-medium">{text.hosts[launch.host]}</span>
            <span className="min-w-0 truncate text-xs text-muted-foreground">{launchSource(text, launch)}</span>
            <time className="text-xs text-muted-foreground tabular-nums" dateTime={launch.created_at}>{formatDateTime(launch.created_at)}</time>
          </div>
          <LaunchStatusBadge status={launch.status} />
        </DialogTrigger>
        {open && (
          <DialogContent showCloseButton={false} className="max-h-[85dvh] overflow-y-auto sm:max-w-lg">
            <DialogHeader className="min-w-0">
              <DialogTitle>{text.historyTitle}</DialogTitle>
              <DialogDescription>{shortId} · {formatDateTime(launch.created_at)}</DialogDescription>
            </DialogHeader>
            <HistoryDetail id={launch.id} />
            <DialogFooter>
              <DialogClose render={<Button type="button" variant="outline" />}>{text.close}</DialogClose>
            </DialogFooter>
          </DialogContent>
        )}
      </Dialog>
    </li>
  );
}

export function LaunchHistory({ onRefresh }: { onRefresh: () => void }) {
  const t = useT();
  const text = t.sessionLaunch;
  const [status, setStatus] = useState<LaunchStatus | ''>('');
  const history = useSessionLaunchHistory(status);
  return (
    <section aria-label={text.historyTitle} className="space-y-3 border-t pt-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 className="text-sm font-medium">{text.historyTitle}</h3>
          <p className="text-xs text-muted-foreground">{text.historyLimit}</p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <select
            aria-label={text.filter}
            className="h-7 rounded-lg border border-input bg-background px-2 text-xs focus-visible:ring-3 focus-visible:ring-ring/50"
            value={status}
            onChange={(event) => setStatus(event.target.value as LaunchStatus | '')}
          >
            <option value="">{text.allStatuses}</option>
            {launchStatuses.map((key) => <option key={key} value={key}>{text.status[key]}</option>)}
          </select>
          <Button type="button" size="sm" variant="outline" onClick={() => { void history.refetch(); onRefresh(); }} disabled={history.isFetching}>{text.refresh}</Button>
        </div>
      </div>
      {history.error && <p role="alert" className="text-sm text-destructive-ink">{launchError(text, history.error)}</p>}
      {history.isPending && <p role="status" className="text-sm text-muted-foreground">{t.common.loading}</p>}
      {history.data?.length === 0 && <p className="text-sm text-muted-foreground">{text.noRecords}</p>}
      {!!history.data?.length && <ul className="divide-y overflow-hidden rounded-lg border">
        {history.data.map((launch) => <HistoryRow launch={launch} key={launch.id} />)}
      </ul>}
    </section>
  );
}
