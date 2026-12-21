/**
 * When a page's queries are fetched again without anyone asking.
 *
 * The service pushes two things: the tables it has just written rows of, whoever wrote
 * them (aiteam.api.table_changes), and the events of its log. The tables are what keeps
 * a page complete: not every write has an event. Events only make some changes show
 * sooner. What no message brings (a write of another process, or of a service from before
 * this update, which pushes events only) a poll picks up: pollPushedQueries. While the
 * connection is cut nothing is pushed: once it is back, whatever keeps itself current
 * (it is pushed, or it polls) is read again at once (useRealtimeEvents).
 *
 * Which tables a query reads is not decided here but recorded from the service's real
 * reads and writes in tests/fixtures/page-refresh.json, which both test suites hold to:
 * tests/integration/api/test_page_refresh.py and dashboard/tests/page-refresh.test.mjs.
 */
import type { Query, QueryClient } from '@tanstack/react-query';
import { OVERVIEW } from './overviewKeys';
import type { LiveTeam } from './teamOverview';
import { TEAM_LIVE_AGENTS, TEAM_RECENT_MEMBERS } from './teamOverviewKeys';

/** Query family (first element of the query key) -> shortest time between two refreshes. */
type Refresh = Record<string, number>;

const CHANGE_MS = 3_000;
// Every tool call writes these tables and changes little more than a time or a count.
const BUSY_TABLE_MS = 20_000;
const WATCHED_MS = 5_000; // what people watch live; its answers are a few KB

export const FALLBACK_REFRESH_MS = 60_000;

export const TABLE_READERS: Record<string, Refresh> = {
  teams: {
    teams: CHANGE_MS, 'team-names': CHANGE_MS, meetings: CHANGE_MS, 'project-task-wall': CHANGE_MS,
    [TEAM_LIVE_AGENTS]: CHANGE_MS, [OVERVIEW]: CHANGE_MS,
  },
  agents: { teams: BUSY_TABLE_MS, [TEAM_LIVE_AGENTS]: WATCHED_MS, [OVERVIEW]: BUSY_TABLE_MS },
  // The overview's "what each session does" line: a word per tool call, not worth more. The
  // activity page's event list shows tool calls from this table, and the live agents what
  // each is doing: a call's end may write nothing else.
  agent_activities: {
    activities: WATCHED_MS, events: BUSY_TABLE_MS, [TEAM_LIVE_AGENTS]: WATCHED_MS, [OVERVIEW]: BUSY_TABLE_MS,
  },
  tasks: {
    tasks: CHANGE_MS, 'task-wall': CHANGE_MS, 'project-task-wall': CHANGE_MS, notices: CHANGE_MS, [OVERVIEW]: CHANGE_MS,
  },
  task_memos: { tasks: CHANGE_MS, 'project-task-wall': CHANGE_MS },
  events: {
    events: BUSY_TABLE_MS, decisions: BUSY_TABLE_MS, [OVERVIEW]: BUSY_TABLE_MS,
  },
  meetings: { meetings: CHANGE_MS },
  meeting_messages: { meetings: CHANGE_MS },
  workflow_runs: { workflows: CHANGE_MS },
  workflow_agents: { workflows: CHANGE_MS },
  reports: { reports: CHANGE_MS },
  projects: { projects: CHANGE_MS, 'project-task-wall': CHANGE_MS, [OVERVIEW]: CHANGE_MS },
  phases: { projects: CHANGE_MS },
  // What waits on the user: the counts (rail, banner, pending page) with the lists they count.
  notices: { notices: CHANGE_MS },
  leader_briefings: { notices: CHANGE_MS, briefings: CHANGE_MS },
};

/** By the start of the event type: changes worth showing before their busy table's turn. */
export const EVENT_READERS: Record<string, Refresh> = {
  // A session that starts or stops shows in the side rail before its busy table's turn.
  'agent.': { teams: CHANGE_MS, [TEAM_LIVE_AGENTS]: CHANGE_MS, [OVERVIEW]: CHANGE_MS },
  'decision.': { decisions: CHANGE_MS },
};

/** The families a write the service pushes refreshes. */
export const PUSHED_FAMILIES: ReadonlySet<string> = new Set(Object.values(TABLE_READERS).flatMap(Object.keys));

/** Every query of a pushed family also polls, unless it sets a shorter interval itself. */
export function pollPushedQueries(client: QueryClient) {
  for (const family of PUSHED_FAMILIES) client.setQueryDefaults([family], { refetchInterval: FALLBACK_REFRESH_MS });
}

/** Whether a query shown reads again on its own: one of its enabled observers polls. A read made once on opening does not. */
export function polls(query: Query): boolean {
  return query.observers.some(({ options: { enabled = true, refetchInterval } }) => {
    const on = typeof enabled === 'function' ? enabled(query) : enabled;
    const every = typeof refetchInterval === 'function' ? refetchInterval(query) : refetchInterval;
    return on !== false && typeof every === 'number' && every > 0;
  });
}

/** Who of each team works, and how many members it has, by an answer of the working half. */
function workingKey(answer: { data: LiveTeam[] }): string {
  return answer.data.map((team) => `${team.id}:${team.agent_count}:${team.agents.map((agent) => agent.id).sort()}`).sort().join(' ');
}

/**
 * The members of the active teams are one list read in two halves: those at work, pushed and
 * polled, and the others, read on demand and polled (teamOverview.ts). A member that stops leaves
 * the working half at its next read; the others were read while it still worked and do not list
 * it. So an answer of the working half that lists or counts other members than the last has the
 * others read again, however it was learnt: pushed, polled or after the connection came back.
 */
export function followWorkingMembers(client: QueryClient) {
  const seen = new Map<string, string>();
  return client.getQueryCache().subscribe((event) => {
    if (event.type !== 'updated' || event.action.type !== 'success') return;
    const { queryKey, queryHash, state } = event.query;
    if (queryKey[0] !== TEAM_LIVE_AGENTS) return;
    const working = workingKey(state.data as { data: LiveTeam[] });
    const before = seen.get(queryHash);
    seen.set(queryHash, working);
    if (before !== undefined && before !== working) void client.invalidateQueries({ queryKey: [TEAM_RECENT_MEMBERS] });
  });
}
