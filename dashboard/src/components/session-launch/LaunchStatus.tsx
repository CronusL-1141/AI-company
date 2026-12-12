import { Badge } from '@/components/ui/badge';
import { useT } from '@/i18n';
import type { LaunchStatus } from '@/api/sessionLaunch';

export function LaunchStatusBadge({ status }: { status: LaunchStatus }) {
  const t = useT().sessionLaunch;
  const variants = {
    preparing: 'secondary',
    opened: 'secondary',
    arrived: 'default',
    manual: 'outline',
    failed: 'destructive',
    unknown: 'outline',
  } as const;
  return <Badge variant={variants[status]}>{t.status[status]}</Badge>;
}
