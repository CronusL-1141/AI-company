import { useEffect } from 'react';
import { useUsageHarnesses } from '@/api/usageSeries';
import { SegmentedControl } from '@/components/shared/SegmentedControl';
import { useT } from '@/i18n';
import { useHarnessChoice } from '@/lib/harnessChoice';

/** Whose models a host runs, as people call them; a host not named here goes by its own id. */
const NAMES: Record<string, string> = { 'claude-code': 'Claude', codex: 'Codex' };

/** Narrows the page to one provider: every host with usage on record, and nothing to switch where that is one. */
export function ProviderSwitch() {
  const text = useT().usageOverview;
  const { data: hosts } = useUsageHarnesses();
  const [chosen, choose] = useHarnessChoice();
  const offered = hosts && hosts.length > 1 ? hosts : [];
  // Once it is offered no more, as when the only computer that brought it was removed, nothing here could undo the choice.
  const gone = hosts !== undefined && chosen !== '' && !offered.includes(chosen);
  useEffect(() => {
    if (gone) choose('');
  }, [gone, choose]);
  if (offered.length === 0) return null;
  return (
    <SegmentedControl label={text.providerLabel} value={chosen} onChange={choose}
      options={[{ value: '', label: text.allProviders }, ...offered.map((host) => ({ value: host, label: NAMES[host] ?? host }))]} />
  );
}
