import { useEffect, useRef } from 'react';
import { useServiceIsOld } from '@/api/health';
import { useOverview } from '@/api/overview';
import { useNodeFilter } from '@/stores/nodeFilter';

/**
 * The overview the frame and the overview page share, its sessions those of the machine chosen in
 * the header; an older service has none to ask for. While its last request failed, the desk is cut off.
 */
export function useDeskOverview() {
  return useOverview(useNodeFilter((state) => state.node), useServiceIsOld() === false);
}

/**
 * For a read made on opening, with no refresh of its own: one that failed is asked again once the desk is
 * back in touch with the service, its overview answering again. A read that came is never read again here.
 */
export function useReadAgainWhenBack({ isError, refetch }: { isError: boolean; refetch: () => unknown }) {
  const cutOff = useDeskOverview().isError;
  const wasCutOff = useRef(cutOff);
  useEffect(() => {
    if (wasCutOff.current && !cutOff && isError) void refetch();
    wasCutOff.current = cutOff;
  }, [cutOff, isError, refetch]);
}
