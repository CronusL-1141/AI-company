import { useEffect, useSyncExternalStore } from 'react';
import { chooseScheme, currentSchemeChoice, followScheme, subscribeSchemeChoice, type SchemeChoice } from '@/lib/scheme';

/** The scheme chosen in Settings, and how to change it. */
export function useSchemeChoice(): [SchemeChoice, (choice: SchemeChoice) => void] {
  const choice = useSyncExternalStore(subscribeSchemeChoice, currentSchemeChoice, () => 'system' as const);
  return [choice, chooseScheme];
}

/** Keeps the page on the scheme in force for as long as the app is open. */
export function useFollowScheme() {
  useEffect(followScheme, []);
}
