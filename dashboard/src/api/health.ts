import { useQuery, type QueryClient } from '@tanstack/react-query';
import { apiFetch } from '@/api/client';

/** GET /api/health (aiteam.types.HealthAnswer): what the pages read of it. */
export interface ServiceHealth {
  status: string;
  version: string;
  /** Interface generations the service speaks; a service before 1.19 names none. */
  contract?: { current: number };
  pid?: number;
  db_path?: string;
  data_dir?: string;
  cc_config_dir?: string;
  /** Where the running code came from: a source checkout, the desktop app or an installed package. */
  provider?: { kind: string; code_root: string; python: string } | null;
}

/** The first interface generation (API_CONTRACT in hook_core.py) with every endpoint the pages use. */
const PAGES_NEED_CONTRACT = 9;

function isOutdated({ contract }: ServiceHealth) {
  return (contract?.current ?? 0) < PAGES_NEED_CONTRACT;
}

const versionQuery = {
  queryKey: ['health', 'version'],
  queryFn: () => apiFetch<ServiceHealth>('/api/health'),
  staleTime: 5 * 60_000,
};

/** Ask ahead: most pages wait for the answer (NeedsCurrentService). */
export function prefetchApiVersion(client: QueryClient) {
  return client.prefetchQuery(versionQuery);
}

/** 后端版本真相源：/api/health 直出 aiteam.__version__（勿在前端写死版本号）。 */
export function useApiVersion() {
  return useQuery({
    ...versionQuery,
    refetchOnWindowFocus: false,
    // Until an old service is replaced: the pages come back on their own.
    refetchInterval: ({ state }) => (state.data && isOutdated(state.data) ? 5_000 : false),
  });
}

/** Whether the service is too old for the pages; undefined until it has answered. One that
 *  cannot be asked is taken for current: the page's own requests then say what is wrong. */
export function useServiceIsOld() {
  const { data, failureCount } = useApiVersion();
  if (data) return isOutdated(data);
  return failureCount > 0 ? false : undefined;
}
