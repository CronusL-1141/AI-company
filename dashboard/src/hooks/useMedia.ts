import { useCallback, useSyncExternalStore } from 'react';

/** Whether a media query matches now; follows it as it changes. */
export function useMedia(query: string): boolean {
  const subscribe = useCallback((notify: () => void) => {
    const list = window.matchMedia(query);
    list.addEventListener('change', notify);
    return () => list.removeEventListener('change', notify);
  }, [query]);
  return useSyncExternalStore(subscribe, () => window.matchMedia(query).matches, () => false);
}

/** The colour scheme the system asks for. */
export function useSystemScheme(): 'light' | 'dark' {
  return useMedia('(prefers-color-scheme: dark)') ? 'dark' : 'light';
}

/** The phone layout of the desk: no side rail, a tab bar at the bottom (desk.css). */
export const PHONE = '(max-width: 620px)';
