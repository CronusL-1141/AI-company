import { useServiceIsOld } from '@/api/health';
import { useOverview } from '@/api/overview';

/** The overview the frame and the overview page share; an older service has none to ask for. */
export function useDeskOverview() {
  return useOverview(useServiceIsOld() === false);
}
