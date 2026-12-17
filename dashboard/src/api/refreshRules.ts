/**
 * When a page's queries are fetched again without anyone asking.
 *
 * The service pushes two things: the tables it has just written rows of, whoever wrote
 * them (aiteam.api.table_changes), and the events of its log. The tables are what keeps
 * a page complete: not every write has an event. Events only make some changes show
 * sooner. A write the service cannot see (another process, a lost connection) is picked
 * up by the query's own FALLBACK_REFRESH_MS.
 *
 * Which tables a query reads is not decided here but recorded from the service's real
 * reads and writes in tests/fixtures/page-refresh.json, which both test suites hold to:
 * tests/integration/api/test_page_refresh.py and dashboard/tests/page-refresh.test.mjs.
 */
import { TEAM_DASHBOARD_SUMMARY, TEAM_LIVE_AGENTS } from './teamOverviewKeys';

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
    [TEAM_DASHBOARD_SUMMARY]: CHANGE_MS, [TEAM_LIVE_AGENTS]: CHANGE_MS,
  },
  agents: { teams: BUSY_TABLE_MS, [TEAM_DASHBOARD_SUMMARY]: BUSY_TABLE_MS, [TEAM_LIVE_AGENTS]: WATCHED_MS },
  agent_activities: { activities: WATCHED_MS },
  tasks: {
    tasks: CHANGE_MS, 'task-wall': CHANGE_MS, 'project-task-wall': CHANGE_MS,
    [TEAM_DASHBOARD_SUMMARY]: CHANGE_MS,
  },
  task_memos: { tasks: CHANGE_MS, 'project-task-wall': CHANGE_MS },
  events: { events: BUSY_TABLE_MS, 'failure-events': BUSY_TABLE_MS, decisions: BUSY_TABLE_MS },
  meetings: { meetings: CHANGE_MS },
  meeting_messages: { meetings: CHANGE_MS },
  workflow_runs: { workflows: CHANGE_MS },
  workflow_agents: { workflows: CHANGE_MS },
  projects: { projects: CHANGE_MS, 'project-task-wall': CHANGE_MS },
  phases: { projects: CHANGE_MS },
};

/** By the start of the event type: changes worth showing before their busy table's turn. */
export const EVENT_READERS: Record<string, Refresh> = {
  'agent.': { teams: CHANGE_MS, [TEAM_DASHBOARD_SUMMARY]: CHANGE_MS, [TEAM_LIVE_AGENTS]: CHANGE_MS },
  'task.': { 'failure-events': CHANGE_MS },
  'decision.': { decisions: CHANGE_MS },
};
