import { useSearchParams } from 'react-router-dom';
import { withParam } from './searchParams';

const PARAM = 'harness';

/** The host whose usage is shown, '' for all. It is in the address, so a reload keeps it; changing it is no step of history. */
export function useHarnessChoice(): [string, (harness: string) => void] {
  const [search, setSearch] = useSearchParams();
  return [search.get(PARAM) ?? '', (harness) => setSearch(withParam(PARAM, harness), { replace: true })];
}
