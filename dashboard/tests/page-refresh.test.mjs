// Every write that changes what an open page shows makes that page ask again.
//
// fixtures/page-refresh.json is recorded from the real service by
// tests/integration/api/test_page_refresh.py: what a connected page is sent for each kind
// of write, the tables whose rows changed, and the tables each request reads.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';
import ts from 'typescript';
import { QueryClient } from '@tanstack/react-query';
import { harness } from './realtime-harness.mjs';

const require = createRequire(import.meta.url);
const record = JSON.parse(readFileSync(new URL('./fixtures/page-refresh.json', import.meta.url), 'utf8'));

/** A loader of src modules that takes the given modules in place of the real ones. */
function loader(mocks) {
  const load = (path) => {
    const code = ts.transpileModule(readFileSync(new URL(`../src/${path}.ts`, import.meta.url), 'utf8'), {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } }).outputText;
    const module = { exports: {} };
    new Function('require', 'module', 'exports', code)((name) => mocks[name]
      ?? (name.startsWith('./') ? load(`api/${name.slice(2)}`) : name.startsWith('@/') ? load(name.slice(2)) : require(name)),
    module, module.exports);
    return module.exports;
  };
  return load;
}

/** Every query the hooks of src/api repeat on demand: family, address, and how often it polls. */
async function queries() {
  const asked = [];
  let address;
  const load = loader({
    '@tanstack/react-query': { keepPreviousData: (previous) => previous,
      useQuery: (query) => { if (query.enabled !== false) asked.push(query); return {}; } },
    './client': { apiFetch: async (url) => { address = url; return []; } },
    '@/api/client': { apiFetch: async (url) => { address = url; return []; } },
  });
  const { EVERY_NODE } = load('lib/nodes');
  const client = new QueryClient();
  load('api/refreshRules').pollPushedQueries(client);
  load('api/teams').useActiveTeams('PROJECT');
  load('api/teams').useTeamNames('');
  load('api/agents').useAgents('TEAM');
  load('api/teamOverview').useLiveTeamAgents(EVERY_NODE);
  load('api/meetings').useMeetings({ projectId: '', page: 0 });
  load('api/meetings').useMeeting('MEETING');
  load('api/meetings').useMeetingMessages('MEETING');
  load('api/activities').useAgentActivities('AGENT');
  load('api/tasks').useTask('TASK');
  load('api/tasks').useTaskSubtasks('TASK', true);
  load('api/taskMemo').useTaskMemo('TASK');
  load('api/tasks').useWaitingUserTasks('');
  load('api/notices').useNoticeSummary('en');
  load('api/notices').useNotices({ status: 'waiting', language: 'en' });
  load('api/briefings').useBriefings('pending', undefined, undefined, true);
  load('api/tasks').useProjectTaskWall('PROJECT');
  load('api/events').useEvents({ limit: 50 });
  load('api/events').useFailureEvents();
  load('api/decisions').useDecisions('TEAM');
  load('api/workflows').useWorkflows();
  load('api/workflows').useWorkflow('RUN');
  load('api/workflows').useWorkflowAgents('RUN', false);
  load('api/projects').useProjects();
  load('api/projects').useProject('PROJECT');
  load('api/projects').useProjectBriefs();
  load('api/projects').useProjectSummary('PROJECT');
  load('api/overview').useOverview(EVERY_NODE);
  const result = [];
  for (const query of asked) {
    await query.queryFn({ signal: new AbortController().signal });
    const { refetchInterval } = client.defaultQueryOptions(query);
    const poll = typeof refetchInterval === 'function' ? refetchInterval({ state: {} }) : refetchInterval;
    result.push({ family: query.queryKey[0], request: address, poll });
  }
  return result;
}

// Tables a request reads whose writes do not refresh it at once, and why. Its poll does.
const LEFT_TO_THE_POLL = {
  // The wall reads its own tasks' status changes, written together with the task; every
  // tool call writes to both tables.
  '/api/projects/PROJECT/task-wall?limit=500&fields=card': ['events', 'agents'],
  // Counts and activity of whole projects: every thirty seconds, as before.
  '/api/projects/briefs': ['teams', 'tasks', 'agents'],
  '/api/projects/PROJECT/summary': ['teams', 'tasks', 'agents', 'events', 'task_memos'],
};

test('the recorded requests are the ones the pages make', async () => {
  const pages = (await queries()).map(({ family, request }) => `${family} ${request}`).sort();
  assert.deepEqual(pages, record.reads.map(({ family, request }) => `${family} ${request}`).sort());
});

test('every request polls within a minute, for what no message brings', async () => {
  for (const { request, poll } of await queries()) assert.ok(poll > 0 && poll <= 60_000, `${request}: ${poll}`);
  const app = readFileSync(new URL('../src/App.tsx', import.meta.url), 'utf8');
  assert.match(app, /^pollPushedQueries\(queryClient\);$/m);
  assert.match(app, /^followWaitingCounts\(queryClient\);$/m);
});

test('what waits on the user: a count that changes, however its poll learnt it, brings its lists along', async () => {
  // Given the pending page's lists in the cache, and the counts the rail shows
  const { followWaitingCounts, noticeSummaryPath } = loader({ './client': { apiFetch: async () => [] } })('api/notices');
  const client = new QueryClient();
  followWaitingCounts(client);
  const lists = [['notices', 'list', { status: 'waiting', language: 'en' }], ['briefings', 'pending', '', '', true],
    ['task-wall', 'waiting-user', '']];
  const others = [['notices', 'summary', 'zh'], ['task-wall', 'PROJECT'], ['projects']];
  const fresh = () => [...lists, ...others].forEach((key) => client.setQueryData(key, { fresh: true }));
  const counted = (notices, briefings, tasks) => client.fetchQuery({ queryKey: ['notices', 'summary', 'en'],
    staleTime: 0, queryFn: () => ({ notices, briefings, tasks, total: notices + briefings + tasks, path: noticeSummaryPath('en') }) });
  const invalidated = () => [...lists, ...others].filter((key) => client.getQueryState(key).isInvalidated);
  fresh();
  await counted(1, 1, 0);
  assert.deepEqual(invalidated(), [], 'the first answer is what the lists were fetched with');
  // When a poll brings the same counts, Then the lists are left alone
  await counted(1, 1, 0);
  assert.deepEqual(invalidated(), []);
  // When a poll brings other counts (a snooze ran out, another process wrote), Then every list it counts is fetched again
  for (const next of [[2, 1, 0], [2, 0, 0], [2, 0, 1]]) {
    fresh();
    await counted(...next);
    assert.deepEqual(invalidated(), lists, JSON.stringify(next));
  }
});

for (const [what, { changed, events, tables }] of Object.entries(record.writes)) {
  test(`pages follow: ${what}`, (t) => {
    const h = harness(t);
    events.forEach((type) => h.emit(type));
    h.changed(...tables);
    t.mock.timers.tick(200);
    for (const { family, request, tables: read } of record.reads) {
      const stale = read.filter((table) => changed.includes(table) && !LEFT_TO_THE_POLL[request]?.includes(table));
      if (stale.length > 0) assert.ok(h.invalidations.includes(family), `${request} reads ${stale}`);
    }
  });
}
