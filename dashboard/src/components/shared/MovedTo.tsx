import { Navigate, useLocation } from 'react-router-dom';

/** An old address that opens another page, the address's parameters kept: a bookmark still lands where it meant. */
export function MovedTo({ path }: { path: string }) {
  const { search } = useLocation();
  return <Navigate to={{ pathname: path, search }} replace />;
}
