import { useRef, useState, type ChangeEvent } from 'react';
import { Download, Upload } from 'lucide-react';
import { downloadUsage, uploadUsage, useRefreshUsageTransfer } from '@/api/usageTransfer';
import { Button } from '@/components/ui/button';
import { useT } from '@/i18n';
import { wholeCount } from './measures';
import { TransferFeedback, transferReason, type TransferNotice } from './TransferFeedback';

export function UsageTransferControls() {
  const all = useT();
  const t = all.usageOverview.transfer;
  const chooseFile = useRef<HTMLInputElement>(null);
  const upload = useRef<AbortController | null>(null);
  const [pending, setPending] = useState<'export' | 'import' | null>(null);
  const [notice, setNotice] = useState<TransferNotice | null>(null);
  const refresh = useRefreshUsageTransfer();

  async function exportFile() {
    setPending('export');
    setNotice(null);
    try {
      const { blob, filename, omittedRequests } = await downloadUsage();
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = filename;
      document.body.append(link);
      link.click();
      link.remove();
      // Let the browser start reading the object URL before releasing it.
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      const detail = omittedRequests > 0n ? ` ${t.exportOmitted(wholeCount(omittedRequests))}` : '';
      setNotice({ text: t.downloadStarted + detail });
    } catch (error) {
      setNotice({ text: t.failed(transferReason(error, all)), failed: true });
    } finally {
      setPending(null);
    }
  }

  async function importFile(event: ChangeEvent<HTMLInputElement>) {
    const file = event.currentTarget.files?.[0];
    event.currentTarget.value = '';
    if (!file) return;
    const controller = new AbortController();
    upload.current = controller;
    setPending('import');
    setNotice(null);
    try {
      const result = await uploadUsage(file, controller.signal);
      setNotice({ text: t.added(result.name, wholeCount(result.added_requests), wholeCount(result.existing_requests)) });
    } catch (error) {
      setNotice(controller.signal.aborted ? { text: t.stopped }
        : { text: t.failed(transferReason(error, all)), failed: true });
    } finally {
      upload.current = null;
      setPending(null);
      // A failed upload can have an incomplete import already committed by the service.
      await refresh();
    }
  }

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center gap-2">
        <Button variant="outline" size="sm" disabled={pending !== null} onClick={() => void exportFile()}>
          <Download aria-hidden />{pending === 'export' ? t.exporting : t.exportFile}
        </Button>
        <Button variant="outline" size="sm" disabled={pending !== null} onClick={() => chooseFile.current?.click()}>
          <Upload aria-hidden />{pending === 'import' ? t.importing : t.importFile}
        </Button>
        <input ref={chooseFile} type="file" hidden accept=".jsonl,.gz,application/gzip,application/x-ndjson"
          aria-label={t.importFile} onChange={(event) => void importFile(event)} />
        {pending === 'import' && <Button variant="ghost" size="sm" onClick={() => upload.current?.abort()}>{t.cancel}</Button>}
      </div>
      <TransferFeedback notice={notice} />
    </div>
  );
}
