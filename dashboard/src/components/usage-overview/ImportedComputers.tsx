import { useState, type FormEvent } from 'react';
import { changeUsageImport, removeUsageImport, useRefreshUsageTransfer, type UsageImportItem, type UsageImportProject } from '@/api/usageTransfer';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { useLang, useT, type Translations } from '@/i18n';
import { parseServerTime } from '@/lib/datetime';
import { importOrigin } from '@/lib/usageDevices';
import { useNodeFilter } from '@/stores/nodeFilter';
import type { Project } from '@/types';
import { wholeCount } from './measures';
import { TransferFeedback, transferReason, type TransferNotice } from './TransferFeedback';

type LocalProject = Pick<Project, 'id' | 'name'>;
type ImportAction = { kind: 'rename'; name: string } | { kind: 'project'; remote: string; local: string | null } | { kind: 'remove' };

function ComputerFacts({ computer }: { computer: UsageImportItem }) {
  const locale = useLang() === 'zh' ? 'zh-CN' : 'en-US';
  const t = useT().usageOverview;
  const date = (value: string, withTime = false) =>
    parseServerTime(value)?.toLocaleString(locale, { dateStyle: 'medium', ...(withTime && { timeStyle: 'short' }) }) ?? value;
  const { first_bucket: first, last_bucket: last } = computer;
  return (
    <ul className="flex flex-wrap gap-x-3 gap-y-0.5 text-xs tabular-nums text-muted-foreground">
      {first && last && <li>{t.transfer.dateRange(date(first), date(last))}</li>}
      <li>{t.transfer.times(wholeCount(computer.requests))}</li>
      <li><time dateTime={computer.exported_at}>{t.transfer.exportedAt(date(computer.exported_at, true))}</time></li>
      <li><time dateTime={computer.imported_at}>{t.transfer.importedAt(date(computer.imported_at, true))}</time></li>
    </ul>
  );
}

function ProjectAssignments({ entries, projects, busy, onChange }: {
  entries: UsageImportProject[];
  projects: LocalProject[];
  busy: boolean;
  onChange: (remote: string, local: string | null) => void;
}) {
  const { transfer: t, deletedProject } = useT().usageOverview;
  return (
    <ul className="space-y-1.5">
      {entries.map((entry) => (
        <li key={entry.id}>
          <label className="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm">
            <span className="min-w-0 break-words">{entry.name}</span>
            <select aria-label={t.assignProject(entry.name)} disabled={busy || (entry.project_id === null && projects.length === 0)}
              className="max-w-full rounded-md border border-input bg-background px-2 py-1 text-sm outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50"
              value={entry.project_id ?? ''} onChange={(event) => onChange(entry.id, event.target.value || null)}>
              <option value="">{entry.project_id === null ? t.chooseProject : t.keepSeparate}</option>
              {entry.project_id && !projects.some(({ id }) => id === entry.project_id) && (
                <option value={entry.project_id}>{deletedProject(entry.project_id.slice(0, 8))}</option>
              )}
              {projects.map(({ id, name }) => <option key={id} value={id}>{name}</option>)}
            </select>
          </label>
        </li>
      ))}
    </ul>
  );
}

function ComputerRow({ computer, projects, busy, onChange }: {
  computer: UsageImportItem;
  projects: LocalProject[];
  busy: boolean;
  onChange: (change: ImportAction) => Promise<boolean>;
}) {
  const all = useT();
  const t = all.usageOverview.transfer;
  const [name, setName] = useState<string | null>(null);
  const unmatched = computer.projects.filter(({ project_id }) => project_id === null);
  const matched = computer.projects.filter(({ project_id }) => project_id !== null);

  async function rename(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const next = name?.trim();
    if (next && await onChange({ kind: 'rename', name: next })) setName(null);
  }

  const assign = (remote: string, local: string | null) => void onChange({ kind: 'project', remote, local });
  return (
    <li className="space-y-2 p-3 sm:px-4">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0 space-y-1">
          <h3 className="break-words text-sm font-semibold">{computer.name}</h3>
          <ComputerFacts computer={computer} />
          {!computer.complete && <p className="text-sm font-medium">{t.incompleteImport}</p>}
        </div>
        <div className="flex flex-wrap items-center gap-1">
          {name === null && <Button variant="outline" size="sm" disabled={busy} onClick={() => setName(computer.name)}>{t.rename}</Button>}
          <Button variant="ghost" size="sm" disabled={busy} onClick={() => void onChange({ kind: 'remove' })}>{t.remove}</Button>
        </div>
      </div>
      {name !== null && (
        <form className="flex flex-wrap items-center gap-2" onSubmit={(event) => void rename(event)}>
          <Input aria-label={t.nameLabel} className="max-w-72" required maxLength={255} autoFocus
            disabled={busy} value={name} onChange={(event) => setName(event.target.value)} />
          <Button size="sm" type="submit" disabled={busy || !name.trim() || name.trim() === computer.name}>{all.common.save}</Button>
          <Button size="sm" variant="ghost" type="button" disabled={busy} onClick={() => setName(null)}>{t.cancel}</Button>
        </form>
      )}
      {unmatched.length > 0 && (
        <div className="space-y-1.5">
          <p className="text-xs text-muted-foreground">{t.unmatched}</p>
          <ProjectAssignments entries={unmatched} projects={projects} busy={busy} onChange={assign} />
        </div>
      )}
      {matched.length > 0 && (
        <details className="space-y-2">
          <summary className="w-fit cursor-pointer text-xs text-muted-foreground">{t.matched}</summary>
          <ProjectAssignments entries={matched} projects={projects} busy={busy} onChange={assign} />
        </details>
      )}
    </li>
  );
}

function changeMessage(change: ImportAction, result: UsageImportItem, t: Translations['usageOverview']['transfer']) {
  switch (change.kind) {
    case 'rename': return t.renamed(result.name);
    case 'project': return t.projectChanged;
    case 'remove': return t.removed(result.name);
  }
}

export function ImportedComputers({ computers, projects, onChange }: {
  computers: UsageImportItem[];
  projects: LocalProject[];
  onChange?: (previous: UsageImportItem, next: UsageImportItem | null) => void;
}) {
  const all = useT();
  const t = all.usageOverview.transfer;
  const refresh = useRefreshUsageTransfer();
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<TransferNotice | null>(null);

  async function changeImport(computer: UsageImportItem, change: ImportAction) {
    setBusy(true);
    setNotice(null);
    try {
      const id = computer.computer_id;
      const removed = change.kind === 'remove';
      const result = removed ? await removeUsageImport(id) : await changeUsageImport(id,
        change.kind === 'rename' ? { name: change.name } : { projects: { [change.remote]: change.local } });
      const filter = useNodeFilter.getState();
      if (removed && filter.usageNode !== null && (filter.usageNode === importOrigin(id) || computers.length === 1)) {
        filter.setUsageNode(null);
      }
      onChange?.(computer, removed ? null : result);
      setNotice({ text: changeMessage(change, result, t) });
      return true;
    } catch (error) {
      setNotice({ text: t.failed(transferReason(error, all)), failed: true });
      return false;
    } finally {
      await refresh();
      setBusy(false);
    }
  }

  return (
    <>
      {computers.length > 0 && (
        <section aria-label={t.computers} className="rounded-lg border">
          <h2 className="border-b px-3 py-2 text-sm font-semibold sm:px-4">{t.computers}</h2>
          <ul className="divide-y">
            {computers.map((computer) => (
              <ComputerRow key={computer.computer_id} computer={computer} projects={projects}
                busy={busy} onChange={(change) => changeImport(computer, change)} />
            ))}
          </ul>
        </section>
      )}
      <TransferFeedback notice={notice} />
    </>
  );
}
