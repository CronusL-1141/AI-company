import { useT } from '@/i18n';

/** Last line of a team picker: how many older teams it leaves out (useTeamNames lists the newest). */
export function TeamsNotListed({ count }: { count: number }) {
  const t = useT();
  if (count <= 0) return null;
  return <p className="px-2 py-1.5 text-xs text-muted-foreground">{t.common.teamsNotListed(count)}</p>;
}
