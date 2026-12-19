import { useId, useState, type FormEvent } from 'react';
import { SquareTerminal } from 'lucide-react';
import { useCreateSessionLaunch, useSessionLaunchSettings, type LaunchHost, type LaunchWhere } from '@/api/sessionLaunch';
import { Button } from '@/components/ui/button';
import {
  Dialog, DialogClose, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, DialogTrigger,
} from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Textarea } from '@/components/ui/textarea';
import { useT } from '@/i18n';
import { LaunchResult } from './LaunchResult';
import { launchError, launchReason } from './launchText';

const MAX_PROMPT_LENGTH = 8000;
const selectClass = 'h-8 w-full rounded-lg border border-input bg-background px-2 text-sm focus-visible:ring-3 focus-visible:ring-ring/50';

interface LaunchTarget {
  cwd: string;
  task?: { id: string; title: string };
}

function LaunchForm({ cwd, task, setPending }: LaunchTarget & { setPending: (pending: boolean) => void }) {
  const t = useT();
  const text = t.sessionLaunch;
  const formId = useId();
  const [host, setHost] = useState<LaunchHost>('codex');
  const [where, setWhere] = useState<LaunchWhere>('auto');
  const [prompt, setPrompt] = useState('');
  const [workingDir, setWorkingDir] = useState(cwd);
  const [model, setModel] = useState('');
  const [accountDir, setAccountDir] = useState('');
  const [focus, setFocus] = useState(true);
  const settings = useSessionLaunchSettings();
  const launch = useCreateSessionLaunch();
  const promptLength = [...prompt].length;
  const unavailable = settings.data?.available === false;
  const unavailableReason = unavailable ? launchReason(text, settings.data?.reason ?? '', text.unavailable) : '';

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (launch.isPending || settings.isPending || unavailable || !workingDir.trim() || !promptLength || promptLength > MAX_PROMPT_LENGTH) return;
    setPending(true);
    launch.mutate({
      host,
      cwd: workingDir,
      prompt,
      where,
      focus,
      ...(task && { task_id: task.id }),
      ...(model && { model }),
      ...(accountDir && { account_dir: accountDir }),
    }, { onSettled: () => setPending(false) });
  }

  if (launch.data) {
    return (
      <>
        <LaunchResult launch={launch.data} />
        <DialogFooter>
          <DialogClose render={<Button type="button" variant="outline" />}>{text.close}</DialogClose>
        </DialogFooter>
      </>
    );
  }

  return (
    <form className="space-y-4" onSubmit={submit}>
      {!unavailable && <DialogDescription>{text.trustHint}</DialogDescription>}
      <fieldset disabled={launch.isPending} className="grid min-w-0 gap-3">
        <div className="grid min-w-0 gap-3 sm:grid-cols-[1fr_2fr]">
          <div className="space-y-1.5">
            <Label htmlFor={`${formId}-host`}>{text.host}</Label>
            <select id={`${formId}-host`} className={selectClass} value={host} onChange={(event) => setHost(event.target.value as LaunchHost)}>
              <option value="codex">{text.hosts.codex}</option>
              <option value="claude_code">{text.hosts.claude_code}</option>
            </select>
          </div>
          <div className="min-w-0 space-y-1.5">
            <Label htmlFor={`${formId}-cwd`}>{text.cwd}</Label>
            <Input id={`${formId}-cwd`} className="font-mono text-xs" required value={workingDir} onChange={(event) => setWorkingDir(event.target.value)} />
          </div>
        </div>
        <div className="space-y-1.5">
          <Label htmlFor={`${formId}-prompt`}>{text.prompt}</Label>
          <Textarea
            id={`${formId}-prompt`}
            className="min-h-28 max-h-[40dvh] resize-y"
            aria-describedby={`${formId}-length`}
            aria-invalid={promptLength > MAX_PROMPT_LENGTH}
            required
            value={prompt}
            onChange={(event) => setPrompt(event.target.value)}
          />
          <p id={`${formId}-length`} className={promptLength > MAX_PROMPT_LENGTH ? 'text-xs text-destructive-ink' : 'text-xs text-muted-foreground'}>
            {text.promptLength(promptLength, MAX_PROMPT_LENGTH)}
          </p>
        </div>
        <details className="rounded-lg border">
          <summary className="cursor-pointer rounded-lg px-3 py-2 text-sm font-medium focus-visible:ring-3 focus-visible:ring-ring/50">
            {text.options}
          </summary>
          <div className="grid gap-3 border-t px-3 py-3 sm:grid-cols-2">
            <div className="space-y-1.5">
              <Label htmlFor={`${formId}-where`}>{text.where}</Label>
              <select id={`${formId}-where`} className={selectClass} value={where} onChange={(event) => setWhere(event.target.value as LaunchWhere)}>
                <option value="auto">{text.auto}</option>
                <option value="orca">{text.methods.orca}</option>
                <option value="terminal">{text.methods.terminal}</option>
              </select>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor={`${formId}-model`}>{text.model}</Label>
              <Input id={`${formId}-model`} value={model} placeholder={text.defaultValue} onChange={(event) => setModel(event.target.value)} />
            </div>
            <div className="space-y-1.5 sm:col-span-2">
              <Label htmlFor={`${formId}-account`}>{text.account}</Label>
              <Input id={`${formId}-account`} value={accountDir} placeholder={text.defaultValue} onChange={(event) => setAccountDir(event.target.value)} />
            </div>
            <label className="flex items-center gap-2 text-sm sm:col-span-2">
              <input type="checkbox" checked={focus} onChange={(event) => setFocus(event.target.checked)} />
              {text.focus}
            </label>
          </div>
        </details>
      </fieldset>
      {unavailable && <p role="alert" className="text-sm text-destructive-ink">{unavailableReason || text.unavailable}</p>}
      {launch.error && <p role="alert" className="text-sm text-destructive-ink">{launchError(text, launch.error)}</p>}
      <DialogFooter>
        <DialogClose render={<Button type="button" variant="outline" disabled={launch.isPending} />}>{text.close}</DialogClose>
        <Button type="submit" disabled={settings.isPending || unavailable || launch.isPending || promptLength > MAX_PROMPT_LENGTH}>
          {launch.isPending ? text.launching : text.open}
        </Button>
      </DialogFooter>
    </form>
  );
}

export function SessionLaunchButton({ cwd, task }: LaunchTarget) {
  const text = useT().sessionLaunch;
  const [open, setOpen] = useState(false);
  const [pending, setPending] = useState(false);
  return (
    <Dialog open={open} onOpenChange={(next) => { if (!pending) setOpen(next); }}>
      <DialogTrigger render={<Button type="button" variant="outline" disabled={!cwd} />}>
        <SquareTerminal aria-hidden="true" />
        {text.open}
      </DialogTrigger>
      {open && (
        <DialogContent showCloseButton={false} className="max-h-[85dvh] overflow-y-auto sm:max-w-lg">
          <DialogHeader className="min-w-0">
            <DialogTitle>{text.open}</DialogTitle>
            {task && <p className="break-words text-sm font-medium">{task.title}</p>}
          </DialogHeader>
          <LaunchForm cwd={cwd} task={task} setPending={setPending} />
        </DialogContent>
      )}
    </Dialog>
  );
}
