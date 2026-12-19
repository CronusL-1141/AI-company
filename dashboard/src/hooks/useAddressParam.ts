import { useSearchParams } from 'react-router-dom';
import { withParam } from '@/lib/searchParams';

/** A page's own setting kept in the address (`?name=`): a reload or a shared link opens the same view. */
export function useAddressParam(name: string): [string, (value: string) => void] {
  const [search, setSearch] = useSearchParams();
  return [search.get(name) ?? '', (value) => setSearch(withParam(name, value), { replace: true })];
}
