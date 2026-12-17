import type { ReactNode } from 'react';
import { Outlet } from 'react-router-dom';
import { RefreshCw } from 'lucide-react';
import { isOutdated, useApiVersion } from '@/api/health';
import { Loading } from '@/components/shared/Loading';
import { useT } from '@/i18n';

/**
 * Around what needs endpoints the service before this update does not have. An update
 * replaces the page files at once but leaves a busy service running, and that one
 * answers an unknown address with 404 and an unknown filter with every row.
 */
export function NeedsCurrentService({ children }: { children?: ReactNode }) {
  const t = useT();
  const { data: service, isPending, failureCount } = useApiVersion();
  if (isPending && failureCount === 0) return <Loading />;
  if (service && isOutdated(service)) {
    return (
      <div role="alert" className="flex flex-col items-center gap-2 py-8 text-center">
        <RefreshCw className="h-8 w-8 text-muted-foreground/40" />
        <h2 className="text-base font-semibold">{t.oldService.title}</h2>
        <p className="max-w-md text-sm text-muted-foreground">{t.oldService.hint}</p>
      </div>
    );
  }
  return children ?? <Outlet />;
}
