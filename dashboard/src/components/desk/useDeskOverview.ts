import { useServiceIsOld } from '@/api/health';
import { useOverview } from '@/api/overview';
import { useNodeFilter } from '@/stores/nodeFilter';

/**
 * The overview the frame and the overview page share, its sessions those of the machine chosen in
 * the header; an older service has none to ask for.
 */
export function useDeskOverview() {
  return useOverview(useNodeFilter((state) => state.node), useServiceIsOld() === false);
}
