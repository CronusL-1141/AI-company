import { useState } from 'react';
import { RefreshCw } from 'lucide-react';
import { useRefreshUsage } from '@/api/usageTransfer';
import { clockTime } from '@/components/desk/deskModel';
import { useT } from '@/i18n';

/** How the last reload by hand ended: not yet (or under way), failed, or read anew at a time. */
type Reloaded = 'not yet' | 'failed' | { at: string };

/** Reads every part of the page anew, and says how that went. */
export function Reload() {
  const text = useT().usageOverview;
  const refresh = useRefreshUsage();
  const [reloaded, setReloaded] = useState<Reloaded>('not yet');
  const reload = async () => {
    setReloaded('not yet');
    try {
      await refresh({ throwOnError: true });
      setReloaded({ at: new Date().toISOString() });
    } catch (error) {
      console.warn('usage reload failed', error);
      setReloaded('failed');
    }
  };
  return (
    <>
      <span className="d-meta end num">
        {typeof reloaded === 'object' && <span role="status">{text.refreshed(clockTime(reloaded.at))}</span>}
        {reloaded === 'failed' && <span role="alert" className="bad">{text.refreshFailed}</span>}
      </span>
      <button type="button" className="d-btn" aria-label={text.refresh} title={text.refresh} onClick={() => void reload()}>
        <RefreshCw className="d-ic" aria-hidden="true" />
      </button>
    </>
  );
}
