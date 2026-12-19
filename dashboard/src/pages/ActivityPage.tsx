import { useState } from 'react';
import { ActivitySummary } from '@/components/activity/ActivitySummary';
import { EventFeed } from '@/components/events/EventFeed';
import { ProjectFilter } from '@/components/desk/ProjectFilter';
import { NeedsCurrentService } from '@/components/shared/NeedsCurrentService';
import { useAddressParam } from '@/hooks/useAddressParam';

/**
 * /events: what the agents did, then what just happened. On top the last day, the tools and the
 * most active members; below the events as they come. The project, in the address, is the whole
 * page's; the team picks the top half, the event type (in the address too) the list below.
 * Only the top half reads answers a service before this release lacks: an old service still
 * running after an update leaves the events in view and names itself in place of the rest.
 */
export function ActivityPage() {
  const [project, setProject] = useAddressParam('project');
  const [team, setTeam] = useState('');
  const projectId = project || undefined;
  return (
    <div className="d-page d-events">
      <div className="d-bar">
        {/* A team belongs to one project: another project starts on every team. */}
        <ProjectFilter value={project} onChange={(next) => { setProject(next); setTeam(''); }} />
      </div>
      <NeedsCurrentService>
        <ActivitySummary projectId={projectId} teamId={team} onTeam={setTeam} />
      </NeedsCurrentService>
      <EventFeed projectId={projectId} />
    </div>
  );
}
