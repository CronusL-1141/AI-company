import { useT } from '@/i18n';

/** What stands where an answer did not come: never the last one shown as if it were current. */
export function LoadFailed({ error }: { error: Error }) {
  const t = useT();
  return (
    <p role="alert" className="rounded border border-destructive-line bg-destructive-soft px-3 py-2 text-sm text-destructive-ink">
      {t.common.loadFailed(error.message)}
    </p>
  );
}
