import { useMemo, useState } from 'react';
import { Skeleton } from '@/components/ui/skeleton';
import { Bot } from '@/components/desk/Bot';
import { FoldToggle } from '@/components/desk/Fold';
import { ProjectFilter } from '@/components/desk/ProjectFilter';
import { useAddressParam } from '@/hooks/useAddressParam';
import { ContextWatermarkText } from '@/components/shared/ContextWatermarkBar';
import { LiveIndicator } from '@/components/shared/LiveIndicator';
import { RelativeTime } from '@/components/shared/RelativeTime';
import { mergeMembers, useLiveTeamAgents, useRecentMembers, type TeamOverviewAgent } from '@/api/teamOverview';
import { useNodeFilter } from '@/stores/nodeFilter';
import { useT, type Translations } from '@/i18n';
import { epochMsToIso, formatTime, serverTimeMs } from '@/lib/datetime';
import { agentKindLabel, isFreshWorking, readableAgentName } from '@/lib/agentPresentation';
import { cn } from '@/lib/utils';

type AgentStatus = 'busy' | 'waiting' | 'offline';
const STATUS_ORDER: Record<AgentStatus, number> = { busy: 0, waiting: 1, offline: 2 };

function resolveStatus(agent: TeamOverviewAgent): AgentStatus {
  const s = agent.status?.toLowerCase();
  if (s === 'busy' || s === 'working') return 'busy';
  if (s === 'waiting' || s === 'idle' || s === 'online') return 'waiting';
  return 'offline';
}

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

/** At work now: busy with fresh evidence. Waiting, stale and finished members are the others, folded. */
function partitionAgents(agents: TeamOverviewAgent[], now: number) {
  const sorted = [...agents].sort((a, b) =>
    STATUS_ORDER[resolveStatus(a)] - STATUS_ORDER[resolveStatus(b)] || lastActiveMs(b) - lastActiveMs(a));
  return { active: sorted.filter((agent) => isFreshWorking(agent, now)), dormant: sorted.filter((agent) => !isFreshWorking(agent, now)) };
}

function StatusMark({ agent, t }: { agent: TeamOverviewAgent; t: Translations }) {
  const status = resolveStatus(agent);
  if (status === 'busy') return <LiveIndicator />;
  if (status === 'waiting') return <span className="d-tag warn">{t.agentStatus.waitingLong}</span>;
  return <span className="d-tag mute">{t.agentStatus.offline}</span>;
}

/** One member as the overview's helper cell: who, what it is on, when it last moved; its kind and role on hover. */
function LiveMember({ agent }: { agent: TeamOverviewAgent }) {
  const t = useT();
  const l = t.agentLive;
  const busy = resolveStatus(agent) === 'busy';
  return (
    <div className={cn('d-member', busy && 'busy')} title={`${agentKindLabel(agent, l.harnessUnknown)} · ${l.roleTemplate} ${agent.role}\n${agent.name}`}>
      <Bot harness={agent.harness} mood={busy ? 'open' : 'shut'} />
      <div>
        <span className="name">
          <strong className="cut">{readableAgentName(agent, l.sessionLeader, l.unnamedAgent)}</strong>
          <StatusMark agent={agent} t={t} />
        </span>
        <small className="cut">{agent.current_task ?? <span className="italic">{l.cardNoTask}</span>}</small>
        <small className="d-meta num">
          <span>{agent.role}</span>
          <span>{agent.last_active_at ? <RelativeTime date={agent.last_active_at} /> : l.cardNeverActive}</span>
          <ContextWatermarkText watermark={agent} named />
        </small>
      </div>
    </div>
  );
}

/**
 * /agent-live: who is at work right now and on what, by team. The members not at work are counted
 * and listed once unfolded. The project is in the address.
 */
export function AgentLivePage() {
  const t = useT();
  const l = t.agentLive;
  const [project, setProject] = useAddressParam('project');
  const [showDormant, setShowDormant] = useState(false);
  const { agents, total, teams, loaded, isLoading, error, refreshedAt } = useAllAgents(project || undefined, showDormant);
  const { active, dormant } = useMemo(() => partitionAgents(agents, refreshedAt || Date.now()), [agents, refreshedAt]);
  const groups = useMemo(() => {
    const byTeam = new Map<string, TeamOverviewAgent[]>();
    for (const agent of active) byTeam.set(agent.team_id, [...(byTeam.get(agent.team_id) ?? []), agent]);
    return [...byTeam].map(([teamId, members]) => {
      const ordered = [...members].sort((a, b) => Number(b.role === 'leader') - Number(a.role === 'leader'));
      const lead = ordered[0];
      // A session's own team is named by its leader; another team by its name.
      const name = lead?.role === 'leader'
        ? [...new Set([agentKindLabel(lead, l.harnessUnknown), readableAgentName(lead, l.sessionLeader, l.unnamedAgent)])].join(' · ')
        : teams.find((team) => team.id === teamId)?.name ?? teamId;
      return { teamId, name, members: ordered };
    });
  }, [active, teams, l]);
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
