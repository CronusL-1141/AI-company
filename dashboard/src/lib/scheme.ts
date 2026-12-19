// Which colour scheme the pages use: the one chosen in Settings, kept in this browser, else the
// system's. <html data-scheme> carries it; src/theme.css has a value of every colour for each.
// index.html applies the same rule before the first paint, so a page never opens in the other one.

export const SCHEME_CHOICES = ['system', 'light', 'dark'] as const;
export type SchemeChoice = (typeof SCHEME_CHOICES)[number];
export type Scheme = 'light' | 'dark';

export const SCHEME_KEY = 'ai-team-os:scheme';
const SYSTEM_DARK = '(prefers-color-scheme: dark)';

/** The stored choice; anything else, or storage that cannot be read, means the system's. */
function storedChoice(): SchemeChoice {
  let stored: string | null = null;
  try {
    stored = localStorage.getItem(SCHEME_KEY);
  } catch (error) {
    console.warn('The colour scheme choice cannot be read here; following the system.', error);
  }
  return SCHEME_CHOICES.find((choice) => choice === stored) ?? 'system';
}

export function schemeFor(choice: SchemeChoice, systemDark: boolean): Scheme {
  if (choice !== 'system') return choice;
  return systemDark ? 'dark' : 'light';
}

// Read once; a choice made here, or in another tab, replaces it.
let choice: SchemeChoice | undefined;
const listeners = new Set<() => void>();

export function currentSchemeChoice(): SchemeChoice {
  return (choice ??= storedChoice());
}

/** Keep a choice for this browser and show it at once; without storage it lasts until the page closes. */
export function chooseScheme(next: SchemeChoice) {
  choice = next;
  try {
    if (next === 'system') localStorage.removeItem(SCHEME_KEY);
    else localStorage.setItem(SCHEME_KEY, next);
  } catch (error) {
    console.warn('The colour scheme choice cannot be kept here; it lasts until the page closes.', error);
  }
  for (const listener of listeners) listener();
}

/** Calls `listener` when the choice changes here or in another tab of this browser. */
export function subscribeSchemeChoice(listener: () => void): () => void {
  const fromOtherTab = (event: StorageEvent) => {
    if (event.key !== SCHEME_KEY && event.key !== null) return;
    choice = storedChoice();
    listener();
  };
  listeners.add(listener);
  window.addEventListener('storage', fromOtherTab);
  return () => {
    listeners.delete(listener);
    window.removeEventListener('storage', fromOtherTab);
  };
}

/** Keeps <html data-scheme> on the scheme in force while the choice or the system changes. */
export function followScheme(): () => void {
  const system = window.matchMedia(SYSTEM_DARK);
  const apply = () => {
    document.documentElement.dataset.scheme = schemeFor(currentSchemeChoice(), system.matches);
  };
  apply();
  system.addEventListener('change', apply);
  const unsubscribe = subscribeSchemeChoice(apply);
  return () => {
    system.removeEventListener('change', apply);
    unsubscribe();
  };
}
