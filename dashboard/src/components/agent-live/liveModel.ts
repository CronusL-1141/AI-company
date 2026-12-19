/** What Agent Live draws from the live members answer: pure, so the page and the tests agree. */
import type { AgentStep, LiveTeam, TeamOverviewAgent } from '@/api/teamOverview';
import type { Translations } from '@/i18n';
import { toolDoing } from '@/components/desk/deskModel';
import { serverTimeMs } from '@/lib/datetime';
import { toolName } from '@/lib/toolNames';

export type MemberStatus = 'busy' | 'waiting' | 'offline';

export function memberStatus(agent: Pick<TeamOverviewAgent, 'status'>): MemberStatus {
  const s = agent.status?.toLowerCase();
  if (s === 'busy' || s === 'working') return 'busy';
  if (s === 'waiting' || s === 'idle' || s === 'online') return 'waiting';
  return 'offline';
}

/** Earlier first; a time not known goes last, and the same instant goes by id. */
function byStart(a: { at: string | null | undefined; id: string }, b: { at: string | null | undefined; id: string }) {
  const known = (at: string | null | undefined) => {
    const ms = serverTimeMs(at);
    return Number.isFinite(ms) ? ms : Infinity;
  };
  const [x, y] = [known(a.at), known(b.at)];
  if (x !== y) return x < y ? -1 : 1;
  return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
}

/**
 * The members by team, in an order that holds from one refresh to the next: the teams as they
 * were formed (a session's team, as the session started), in each its leaders first, then the
 * others as they were sent out, a newcomer last.
 */
export function liveGroups(members: TeamOverviewAgent[], teams: Pick<LiveTeam, 'id' | 'created_at'>[]) {
  const formed = new Map(teams.map((team) => [team.id, team.created_at]));
  const byTeam = new Map<string, TeamOverviewAgent[]>();
  for (const member of members) byTeam.set(member.team_id, [...(byTeam.get(member.team_id) ?? []), member]);
  return [...byTeam]
    .map(([teamId, found]) => ({
      teamId,
      members: [...found].sort((a, b) => Number(b.role === 'leader') - Number(a.role === 'leader')
        || byStart({ at: a.created_at, id: a.id }, { at: b.created_at, id: b.id })),
    }))
    .sort((a, b) => byStart({ at: formed.get(a.teamId), id: a.teamId }, { at: formed.get(b.teamId), id: b.teamId }));
}

// Calls whose target is a file: the card names the file, the whole path is on hover.
const FILE_TOOLS = /^(Read|Write|Edit|MultiEdit|NotebookEdit)$/;

/** A step as a card says it: the call in plain words (an unfamiliar tool by its own name) and what it was on. */
export function stepWords(step: AgentStep, doing: Translations['desk']['doing']): { doing: string; target: string } {
  const kind = toolDoing(step.tool);
  const target = FILE_TOOLS.test(step.tool) ? step.target.split(/[\\/]/).filter(Boolean).pop() ?? step.target : step.target;
  return { doing: kind === 'work' ? toolName(step.tool).name : doing[kind], target };
}
