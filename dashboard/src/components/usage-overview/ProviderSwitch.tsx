import { useUsageHarnesses } from '@/api/usageSeries';
import { SegmentedControl } from '@/components/shared/SegmentedControl';
import { useT } from '@/i18n';
import { useHarnessChoice } from '@/lib/harnessChoice';

/** Whose models a host runs, as people call them; a host not named here goes by its own id. */
const NAMES: Record<string, string> = { 'claude-code': 'Claude', codex: 'Codex' };

/** Narrows the page to one provider: every host with usage on record, and nothing to switch where that is one. */
export function ProviderSwitch() {
  const text = useT().usageOverview;
  const { data: hosts = [] } = useUsageHarnesses();
  const [chosen, choose] = useHarnessChoice();
  if (hosts.length < 2) return null;
  return (
    <SegmentedControl label={text.providerLabel} value={chosen} onChange={choose}
      options={[{ value: '', label: text.allProviders }, ...hosts.map((host) => ({ value: host, label: NAMES[host] ?? host }))]} />
  );
}
