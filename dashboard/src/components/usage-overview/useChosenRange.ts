import { useEffect, useMemo, useState, type RefObject } from 'react';
import { useAddressParam } from '@/hooks/useAddressParam';
import { DEFAULT_RANGE, readRange, writeRange, type UsageRange } from '@/lib/usageRange';

/**
 * The range of a page, in its address, and the way back from picked days to the preset before them:
 * `clear`, or the Escape key wherever on the page the focus is.
 */
export function useChosenRange(page: RefObject<HTMLElement | null>) {
  const [address, setAddress] = useAddressParam('range');
  const range = useMemo(() => readRange(address), [address]);
  const picked = typeof range !== 'string';
  const [preset, setPreset] = useState<UsageRange>(DEFAULT_RANGE);
  if (!picked && range !== preset) setPreset(range);
  const choose = (next: UsageRange) => setAddress(writeRange(next));
  const clear = () => choose(preset);

  useEffect(() => {
    if (!picked) return;
    const escape = (event: KeyboardEvent) => {
      // A menu or a dialog closes with this key too: that one is its own.
      const elsewhere = event.target !== document.body && !page.current?.contains(event.target as Node);
      if (event.key === 'Escape' && !event.defaultPrevented && !elsewhere) clear();
    };
    window.addEventListener('keydown', escape);
    return () => window.removeEventListener('keydown', escape);
  });
  return { range, choose, clear };
}
