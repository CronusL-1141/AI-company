import { Folder } from 'lucide-react';
import type { OverviewSession } from '@/api/overview';
import { useT } from '@/i18n';
import { deskSessionName } from '@/lib/agentPresentation';
import { clockTime } from './deskModel';

/** A session's name on the desk: its title, else the folder it writes in, else when it was opened. */
export function SessionName({ session }: { session: Pick<OverviewSession, 'title' | 'folder' | 'started_at'> }) {
  const desk = useT().desk;
  const name = deskSessionName(session);
  if (name.kind === 'title') return <>{name.text}</>;
  if (name.kind === 'folder') return <span className="d-anon"><Folder aria-hidden="true" />{name.text}</span>;
  return <span className="d-anon">{name.kind === 'started' ? desk.startedAt(clockTime(name.at)) : desk.unnamed}</span>;
}
