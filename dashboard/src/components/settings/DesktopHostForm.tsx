import { useState } from 'react';
import {
  desktopAdapterConflict,
  useDesktopAdapter,
  type DesktopAdapterAction,
  type DesktopAdapterResult,
  type DesktopHost,
} from '@/api/desktop';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Dialog, DialogClose, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, DialogTrigger,
} from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { useT } from '@/i18n';

const DEFAULT_FOLDER = '';
const CUSTOM_FOLDER = 'custom';
const selectClassName = 'h-8 w-full min-w-0 rounded-lg border border-input bg-background px-2 text-base outline-none focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50 disabled:opacity-50 md:text-sm';

function isAbsolutePath(path: string) {
  return /^(\/|[a-z]:[\\/]|\\\\[^\\/]+[\\/][^\\/]+)/i.test(path);
}

type RecoveryAction = Extract<DesktopAdapterAction, 'forget' | 'detach'>;

function configurationAction(status: DesktopAdapterResult | undefined, listed: boolean) {
  if (status?.skipped) {
    switch (status.reason) {
      case 'root_unavailable':
      case 'root_replaced':
        return 'forget';
      case 'cc_prior_source_missing':
      case 'codex_prior_source_missing':
        return 'detach';
      default:
        return undefined;
    }
  }
  if (status?.provider === 'package') {
    if (!listed || status.reason === 'pending_operation' || status.reason.endsWith('_operation_pending')) {
      return undefined;
    }
    return status.ok ? 'disconnect' : 'repair';
  }
  if (status && (!status.ok || status.provider === 'unknown' || status.provider === 'plugin')) return undefined;
  return 'connect';
}

function diagnostic(result: DesktopAdapterResult, fallback: string) {
  return result.message || result.reason || fallback;
}

function ConfigurationStatus({ status }: { status: DesktopAdapterResult | undefined }) {
  const t = useT().desktopSettings;
  if (!status) return <p className="text-sm text-muted-foreground">{t.notChecked}</p>;

  const blocked = status.skipped || !status.ok;
  return (
    <div className="space-y-1.5">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <Badge variant={blocked ? 'destructive' : 'secondary'}>
          {status.skipped ? t.skipped : t.providers[status.provider]}
        </Badge>
        {status.transport === 'http' || status.transport === 'stdio' ? (
          <span className="text-xs text-muted-foreground">{t.transport(status.transport)}</span>
        ) : null}
        {status.hook_version && (
          <span className="min-w-0 break-all text-xs text-muted-foreground">{t.hookVersion(status.hook_version)}</span>
        )}
      </div>
      {blocked && (
        <p role="alert" className="break-words text-sm text-destructive-ink">
          {diagnostic(status, t.checkFailed)}
        </p>
      )}
      {!blocked && status.provider === 'plugin' && (
        <p className="text-sm text-muted-foreground">{t.pluginActive}</p>
      )}
    </div>
  );
}

function ClaudeFileStatus({ summary, kept }: { summary?: string; kept: string[] }) {
  const t = useT().desktopSettings;
  if (!summary && kept.length === 0) return null;

  return (
    <div className="space-y-2 text-sm">
      {summary && (
        <div>
          <p className="font-medium">{t.filePreview}</p>
          <p className="break-words text-muted-foreground">{summary}</p>
        </div>
      )}
      {kept.length > 0 && (
        <div>
          <p className="font-medium">{t.keptFiles}</p>
          <ul className="list-disc space-y-0.5 pl-5 text-muted-foreground">
            {[...new Set(kept)].map((path) => <li key={path} className="break-all font-mono text-xs">{path}</li>)}
          </ul>
        </div>
      )}
    </div>
  );
}

function ConfirmRecoveryAction({ action, status, disabled, onConfirm }: {
  action: RecoveryAction;
  status: DesktopAdapterResult;
  disabled: boolean;
  onConfirm: () => void;
}) {
  const t = useT();
  const labels = t.desktopSettings.recovery[action];
  const [confirmationTarget, setConfirmationTarget] = useState<DesktopAdapterResult>();
  if (confirmationTarget && (disabled || confirmationTarget !== status)) setConfirmationTarget(undefined);
  const open = !disabled && confirmationTarget === status;

  return (
    <Dialog open={open} onOpenChange={(next) => setConfirmationTarget(next ? status : undefined)}>
      <DialogTrigger render={<Button type="button" variant="outline" disabled={disabled}
        className="h-auto min-h-8 whitespace-normal text-left" />}>
        {labels.label}
      </DialogTrigger>
      <DialogContent showCloseButton={false}>
        <DialogHeader>
          <DialogTitle>{labels.label}</DialogTitle>
          <DialogDescription>
            {labels.description}
            <span className="mt-2 block text-foreground">{status.host === 'cc' ? 'Claude Code' : 'Codex'}</span>
            <span className="block break-all font-mono text-xs">{status.root}</span>
          </DialogDescription>
        </DialogHeader>
        <DialogFooter>
          <DialogClose render={<Button type="button" variant="outline" />}>{t.common.cancel}</DialogClose>
          <Button type="button" variant="destructive" disabled={!open}
            onClick={() => {
              if (!open) return;
              setConfirmationTarget(undefined);
              onConfirm();
            }}>
            {labels.confirm}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

interface HostFormProps {
  hosts: DesktopAdapterResult[];
  unavailable: boolean;
}

export function DesktopHostForm({ hosts, unavailable }: HostFormProps) {
  const t = useT().desktopSettings;
  const update = useDesktopAdapter();
  const [host, setHost] = useState<DesktopHost>('cc');
  const [choice, setChoice] = useState(DEFAULT_FOLDER);
  const [customPath, setCustomPath] = useState('');
  const [requestedRoot, setRequestedRoot] = useState('');
  const [reloadTargets, setReloadTargets] = useState<Set<string>>(() => new Set());

  const hostFolders = hosts.filter((entry) => entry.host === host);
  const [defaultFolder, ...registered] = hostFolders;
  const rootOptions = registered.map((entry) => entry.root);
  if (isAbsolutePath(choice) && !rootOptions.includes(choice)) rootOptions.push(choice);
  let root = choice;
  if (choice === DEFAULT_FOLDER) root = defaultFolder?.root ?? '';
  if (choice === CUSTOM_FOLDER) root = customPath;
  const receipt = update.data;
  const result = requestedRoot === root && receipt?.result.host === host ? receipt.result : undefined;
  // Use the physical path returned by a check to match a registered root reached through an alias.
  const physicalRoot = result?.root ?? root;
  const configured = hostFolders.find((entry) => entry.root === physicalRoot);
  // A skipped operation can add a diagnosis that the refreshed list cannot see.
  // Once the listed profile changes again, the new status takes precedence.
  const skippedResult = result?.skipped && configured === receipt?.refreshedProfile ? result : undefined;
  const compatibleProfile = configured?.skipped
    ? configured.reason === skippedResult?.reason
    : configured?.ok && configured.provider === 'package';
  const status = (compatibleProfile ? skippedResult : undefined) ?? configured ?? (result?.skipped ? undefined : result);
  const validRoot = isAbsolutePath(root);
  const busy = unavailable || update.isPending;
  const canAct = validRoot && !busy;
  const needsReload = status?.needs_reload || reloadTargets.has(`${host}:${physicalRoot}`);
  const writeAction = configurationAction(status, Boolean(configured));
  const isRecovery = writeAction === 'forget' || writeAction === 'detach';
  const repairFiles = host === 'cc' && writeAction === 'disconnect' && status?.reason === 'assets_incomplete';
  const lastAction = update.variables?.action;
  // Write receipts report completed changes. Only status reads carry a file preview.
  const fileStatus = configured ?? (lastAction === 'status' ? result : undefined);
  const keptByOperation = (lastAction === 'connect' || lastAction === 'repair')
    && result?.ok && !result.skipped && configured === receipt?.refreshedProfile ? result.kept : [];
  const recovered = result?.ok && !result.skipped && (lastAction === 'forget' || lastAction === 'detach')
    ? t.recovery[lastAction].done : undefined;
  let failure: string | undefined;
  if (update.isError) failure = desktopAdapterConflict(update.error) || t.actionFailed;
  const operationProblem = skippedResult ?? (result?.ok === false && !result.skipped ? result : undefined);
  if (operationProblem && operationProblem !== status) {
    const resultMessage = diagnostic(operationProblem, t.checkFailed);
    if (!status || status.ok || resultMessage !== diagnostic(status, t.checkFailed)) failure = resultMessage;
  }

  function changeChoice(value: string) {
    setChoice(value);
    update.reset();
  }

  function perform(action: DesktopAdapterAction) {
    if (!canAct) return;
    setRequestedRoot(root);
    update.mutate({ host, root: physicalRoot, action }, {
      onSuccess: ({ result: response }) => {
        if (response.needs_reload && !response.skipped) {
          setReloadTargets((targets) => new Set(targets).add(`${response.host}:${response.root}`));
        }
      },
    });
  }

  return (
    <div className="space-y-4">
      <div className="grid gap-3 sm:grid-cols-[minmax(0,1fr)_minmax(0,2fr)]">
        <div className="grid gap-1.5">
          <Label htmlFor="desktop-host">{t.host}</Label>
          <select id="desktop-host" className={selectClassName} value={host}
            disabled={update.isPending}
            onChange={(event) => {
              setHost(event.target.value === 'cc' ? 'cc' : 'codex');
              setCustomPath('');
              changeChoice(DEFAULT_FOLDER);
            }}>
            <option value="cc">Claude Code</option>
            <option value="codex">Codex</option>
          </select>
        </div>
        <div className="grid gap-1.5">
          <Label htmlFor="desktop-root">{t.folder}</Label>
          <select id="desktop-root" className={selectClassName} value={choice}
            disabled={update.isPending} onChange={(event) => changeChoice(event.target.value)}>
            <option value={DEFAULT_FOLDER}>{t.defaultFolder}</option>
            {rootOptions.map((path) => <option key={path} value={path}>{path}</option>)}
            <option value={CUSTOM_FOLDER}>{t.otherFolder}</option>
          </select>
        </div>
      </div>
      {choice === CUSTOM_FOLDER ? (
        <div className="grid gap-1.5">
          <Label htmlFor="desktop-custom-root">{t.absolutePath}</Label>
          <Input id="desktop-custom-root" value={customPath} autoComplete="off" spellCheck={false}
            disabled={update.isPending}
            aria-invalid={customPath !== '' && !validRoot}
            aria-describedby={customPath !== '' && !validRoot ? 'desktop-path-hint' : undefined}
            onChange={(event) => {
              setCustomPath(event.target.value);
              update.reset();
            }} />
          {customPath !== '' && !validRoot && (
            <p id="desktop-path-hint" className="text-xs text-destructive-ink">{t.invalidPath}</p>
          )}
        </div>
      ) : (
        <p className="break-all font-mono text-xs text-muted-foreground">{root || t.noDefaultFolder}</p>
      )}
      <div className="space-y-3 border-t pt-3">
        <ConfigurationStatus status={status} />
        {failure && <p role="alert" className="break-words text-sm text-destructive-ink">{failure}</p>}
        {host === 'cc' && !busy && !failure && status?.ok && !status.skipped && (
          <ClaudeFileStatus summary={fileStatus?.changes[0]} kept={[...(fileStatus?.kept ?? []), ...keptByOperation]} />
        )}
        {recovered && <p role="status" className="text-sm">{recovered}</p>}
        {needsReload && (
          <p role="status" className="rounded-md bg-muted px-2.5 py-2 text-sm">{t.needsReload}</p>
        )}
        <div className="flex flex-wrap items-center gap-2">
          <Button type="button" variant="outline" disabled={!canAct} onClick={() => perform('status')}>
            {t.status}
          </Button>
          {status && isRecovery && (
            <ConfirmRecoveryAction key={JSON.stringify([host, choice, root])}
              action={writeAction} status={status} disabled={!canAct} onConfirm={() => perform(writeAction)} />
          )}
          {repairFiles && (
            <Button type="button" disabled={!canAct} onClick={() => perform('repair')}>
              {t.repair}
            </Button>
          )}
          {writeAction && !isRecovery && (
            <Button type="button" variant={writeAction === 'disconnect' ? 'destructive' : 'default'}
              disabled={!canAct} onClick={() => perform(writeAction)}>
              {t[writeAction]}
            </Button>
          )}
          {update.isPending && <span role="status" className="text-xs text-muted-foreground">{t.working}</span>}
        </div>
      </div>
    </div>
  );
}
