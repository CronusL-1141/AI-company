import { useMemo, useState } from 'react';
import { Skeleton } from '@/components/ui/skeleton';
import { LiveMember } from '@/components/agent-live/LiveMember';
import { liveGroups, memberStatus } from '@/components/agent-live/liveModel';
import { FoldToggle } from '@/components/desk/Fold';
import { ProjectFilter } from '@/components/desk/ProjectFilter';
import { useAddressParam } from '@/hooks/useAddressParam';
import { mergeMembers, useLiveTeamAgents, useRecentMembers, type TeamOverviewAgent } from '@/api/teamOverview';
import { useNodeFilter } from '@/stores/nodeFilter';
import { useT } from '@/i18n';
import { epochMsToIso, formatTime, serverTimeMs } from '@/lib/datetime';
import { agentKindLabel, isFreshWorking, readableAgentName } from '@/lib/agentPresentation';

const STATUS_ORDER = { busy: 0, waiting: 1, offline: 2 } as const;

function lastActiveMs(agent: TeamOverviewAgent): number {
  const ms = serverTimeMs(agent.last_active_at);
  return Number.isFinite(ms) ? ms : 0;
}

/** Working members of the active teams, with their latest others once `showOthers`; `total` counts all. */
function useAllAgents(projectId: string | undefined, showOthers: boolean) {
  const node = useNodeFilter((state) => state.node);
  const { data, isLoading, error, dataUpdatedAt } = useLiveTeamAgents(node, projectId);
  const { data: recent } = useRecentMembers(node, { projectId }, showOthers);
  const teams = data?.data;
  const agents = useMemo(() => mergeMembers(teams?.flatMap((team) => team.agents) ?? [], recent), [teams, recent]);
  const total = teams?.reduce((sum, team) => sum + team.agent_count, 0) ?? 0;
  return { agents, total, teams: teams ?? [], loaded: !!teams, isLoading, error, refreshedAt: dataUpdatedAt };
}

/** At work now: busy with fresh evidence. Waiting, stale and finished members are the others, folded, latest first. */
function partitionAgents(agents: TeamOverviewAgent[], now: number) {
  const dormant = agents.filter((agent) => !isFreshWorking(agent, now)).sort((a, b) =>
    STATUS_ORDER[memberStatus(a)] - STATUS_ORDER[memberStatus(b)] || lastActiveMs(b) - lastActiveMs(a));
  return { active: agents.filter((agent) => isFreshWorking(agent, now)), dormant };
}

/**
 * /agent-live: who is at work right now and on what, by team, in an order a refresh keeps. The
 * members not at work are counted and listed once unfolded. The project is in the address.
 */
export function AgentLivePage() {
  const t = useT();
  const l = t.agentLive;
  const [project, setProject] = useAddressParam('project');
  const [showDormant, setShowDormant] = useState(false);
  const { agents, total, teams, loaded, isLoading, error, refreshedAt } = useAllAgents(project || undefined, showDormant);
  const { active, dormant } = useMemo(() => partitionAgents(agents, refreshedAt || Date.now()), [agents, refreshedAt]);
  const groups = useMemo(() => liveGroups(active, teams).map(({ teamId, members }) => {
    const lead = members[0];
    // A session's own team is named by its leader; another team by its name.
    const name = lead?.role === 'leader'
      ? [...new Set([agentKindLabel(lead, l.harnessUnknown), readableAgentName(lead, l.sessionLeader, l.unnamedAgent)])].join(' · ')
      : teams.find((team) => team.id === teamId)?.name ?? teamId;
    return { teamId, name, members };
  }), [active, teams, l]);
  const dormantCount = total - active.length;
  const leaders = active.filter((agent) => agent.role === 'leader').length;
  const figure = (value: number) => (loaded ? String(value) : '—');

  return (
    <div className="d-page d-live">
      <div className="d-bar">
        <ProjectFilter value={project} onChange={setProject} />
        {loaded && refreshedAt > 0 && (
          <span className="d-meta num end">{l.updatedAt(formatTime(epochMsToIso(refreshedAt), { hour: '2-digit', minute: '2-digit', hour12: false }))}</span>
        )}
      </div>
      <div className="d-state d-figs">
        <dl>
          <div className={leaders ? undefined : 'nil'}><dd className="num">{figure(leaders)}</dd><dt>{l.statBusyLeaders}</dt></div>
          <div className={active.length - leaders ? undefined : 'nil'}><dd className="num">{figure(active.length - leaders)}</dd><dt>{l.statBusyMembers}</dt></div>
          <div className={dormantCount > 0 ? undefined : 'nil'}><dd className="num">{figure(dormantCount)}</dd><dt>{l.statOthers}</dt></div>
        </dl>
      </div>

      {isLoading && <div className="d-members">{[0, 1, 2, 3].map((n) => <Skeleton key={n} className="h-14 w-full" />)}</div>}
      {error && <p role="alert" className="d-trouble inline">{l.loadFailed(error.message)}</p>}
      {!isLoading && !error && total === 0 && <p className="d-none">{l.noAgents}</p>}
      {!isLoading && !error && total > 0 && groups.length === 0 && <p className="d-none">{l.noWorkingAgents}</p>}
      {groups.map((group) => (
        <section key={group.teamId} className="d-panel d-block" data-team-id={group.teamId} aria-label={group.name}>
          <h3>{group.name}<span className="num"> {group.members.length}</span></h3>
          <div className="d-members">{group.members.map((agent) => <LiveMember key={agent.id} agent={agent} />)}</div>
        </section>
      ))}

      {!error && dormantCount > 0 && (
        <section className="d-block">
          <FoldToggle open={showDormant} onToggle={() => setShowDormant((open) => !open)}>{l.dormantSection(dormantCount)}</FoldToggle>
          {showDormant && (
            <div className="d-members">
              {dormant.map((agent) => <LiveMember key={agent.id} agent={agent} />)}
              {dormant.length > 0 && dormantCount > dormant.length && (
                <p className="d-none">{t.common.membersNotListed(dormantCount - dormant.length)}</p>
              )}
            </div>
          )}
        </section>
      )}
    </div>
  );
}
