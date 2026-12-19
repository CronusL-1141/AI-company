/**
 * When a page's queries are fetched again without anyone asking.
 *
 * The service pushes two things: the tables it has just written rows of, whoever wrote
 * them (aiteam.api.table_changes), and the events of its log. The tables are what keeps
 * a page complete: not every write has an event. Events only make some changes show
 * sooner. What no message brings (a write of another process, or of a service from before
 * this update, which pushes events only) a poll picks up: pollPushedQueries.
 *
 * Which tables a query reads is not decided here but recorded from the service's real
 * reads and writes in tests/fixtures/page-refresh.json, which both test suites hold to:
 * tests/integration/api/test_page_refresh.py and dashboard/tests/page-refresh.test.mjs.
 */
import type { QueryClient } from '@tanstack/react-query';
import { OVERVIEW } from './overviewKeys';
import { TEAM_LIVE_AGENTS } from './teamOverviewKeys';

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
  // The overview's "what each session does" line: a word per tool call, not worth more.
  agent_activities: { activities: WATCHED_MS, [OVERVIEW]: BUSY_TABLE_MS },
  tasks: {
    tasks: CHANGE_MS, 'task-wall': CHANGE_MS, 'project-task-wall': CHANGE_MS, notices: CHANGE_MS, [OVERVIEW]: CHANGE_MS,
  },
  task_memos: { tasks: CHANGE_MS, 'project-task-wall': CHANGE_MS },
  events: {
    events: BUSY_TABLE_MS, 'failure-events': BUSY_TABLE_MS, decisions: BUSY_TABLE_MS, [OVERVIEW]: BUSY_TABLE_MS,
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
  'task.': { 'failure-events': CHANGE_MS },
  'decision.': { decisions: CHANGE_MS },
};

/** Every query of a pushed family also polls, unless it sets a shorter interval itself. */
export function pollPushedQueries(client: QueryClient) {
  for (const family of new Set(Object.values(TABLE_READERS).flatMap(Object.keys))) {
    client.setQueryDefaults([family], { refetchInterval: FALLBACK_REFRESH_MS });
  }
}
