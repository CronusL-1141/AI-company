import { useState } from 'react';
import { ActivitySummary } from '@/components/activity/ActivitySummary';
import { EventFeed } from '@/components/events/EventFeed';
import { ProjectFilter } from '@/components/desk/ProjectFilter';
import { useAddressParam } from '@/hooks/useAddressParam';

/**
 * /events: what the agents did, then what just happened. On top the last day, the tools and the
 * most active members; below the events as they come. The project, in the address, is the whole
 * page's; the team picks the top half, the event type (in the address too) the list below.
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
      <ActivitySummary projectId={projectId} teamId={team} onTeam={setTeam} />
      <EventFeed projectId={projectId} />
    </div>
  );
}
