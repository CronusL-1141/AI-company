import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { resolve, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { test } from 'node:test';

const require = createRequire(import.meta.url);
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');
const ts = require('typescript');
const SRC = fileURLToPath(new URL('../src/', import.meta.url));

const team = (id, projectId = 'project-one') => ({ id, name: id, description: '',
  project_id: projectId, status: 'active', config: {}, max_agents: 20, created_at: '2026-09-10T10:00:00Z' });
const agent = (id, teamId, extra = {}) => ({ id, team_id: teamId, name: id, role: 'worker',
  status: 'busy', model: '', system_prompt: '', config: {}, created_at: '2026-09-10T10:00:00Z',
  last_active_at: new Date().toISOString(), ...extra });
const summaryTeam = ({ id, name, project_id, status, origin_node = '', created_at }, agents) => ({
  id, name, project_id, status, origin_node, created_at, agents,
});

const wireMember = ({
  id, team_id, name, role, status, origin_node = '', session_id = null, harness = null,
  last_active_at, current_task = null, ctx_pct = null, ctx_tokens = null, ctx_window = null,
  ctx_tier = null, cc_tool_use_id = null, created_at, dispatch_title = null, last_step = null,
}) => ({
  id, team_id, name, role, status, origin_node, session_id, harness, last_active_at, current_task,
  ctx_pct, ctx_tokens, ctx_window, ctx_tier, cc_tool_use_id, created_at, dispatch_title, last_step,
});

/** The members a batch lists with recent_members=N: the working ones and the latest N others. */
const listedMembers = (agents, recent) => {
  const others = agents.filter((item) => item.status !== 'busy')
    .sort((a, b) => String(b.last_active_at).localeCompare(String(a.last_active_at))).slice(0, recent);
  return agents.filter((item) => item.status === 'busy' || others.includes(item)).map(wireMember);
};

const TEAM_BATCHES = {
  AgentLivePage: ['team-live-agents', '/api/teams/dashboard/live-agents'],
};

function harness(options = {}) {
  const teams = options.teams ?? [team('team-one'), team('team-two')];
  const summaries = options.summaries ?? [
    summaryTeam(teams[0], [agent('one', 'team-one')]),
    summaryTeam(teams[1], [agent('two', 'team-two'), agent('three', 'team-two')]),
  ];
  const batchData = new Map();
  const queries = [];
  const apiCalls = [];
  const projects = options.projects ?? [{ id: 'project-one', name: 'Project One',
    root_path: '/test/project-one', description: '', created_at: '2026-09-10T10:00:00Z' }];
  let stateIndex = 0;
  let translations;
  const ui = new Proxy({}, { get: (_, name) => ({ children, className, role, id }) => {
    const tag = name === 'Card' ? 'section' : name === 'CardTitle' ? 'h2' : name === 'Input' ? 'input' : 'div';
    return React.createElement(tag, { className, role, id, 'data-ui': String(name) }, children);
  } });
  const snapshot = (data, error) => ({ data, error: error ?? null, isLoading: false, isError: Boolean(error) });
  const hooks = {
    useQuery: (query) => {
      queries.push(query);
      const batch = batchData.get(query.queryKey[0]);
      return options.queryResult?.(query)
        ?? snapshot(batch && query.select ? query.select(batch) : batch ?? options.queryData);
    },
    useQueries: ({ queries: items }) => items.map((query) => {
      queries.push(query);
      if (query.queryKey.includes('task-wall')) return snapshot({ stats: { total: 0, completed_count: 0 } });
      return options.queryResult?.(query) ?? snapshot({ data: [] });
    }),
    useQueryClient: () => ({ invalidateQueries() {} }),
    useMutation: options.useMutation ?? (() => ({ mutate() {}, isPending: false })),
  };
  const mocks = {
    react: { ...React, useMemo: (fn) => fn(), useCallback: (fn) => fn,
      useState: (initial) => [options.state?.[stateIndex++] ?? initial, () => {}] },
    'react-router-dom': { Link: ({ children, to }) => React.createElement('a', { href: to }, children),
      useParams: () => options.params ?? {}, useNavigate: () => () => {},
      useSearchParams: () => [new URLSearchParams(options.search ?? ''), () => {}] },
    'lucide-react': new Proxy({}, { get: () => () => null }),
    '@tanstack/react-query': hooks,
    '@/i18n': { useT: () => translations, useLang: () => 'zh', LanguageContext: React.createContext(null) },
    '@/api/client': { apiFetch: async (url) => {
      apiCalls.push(url);
      if (options.apiFetch) return options.apiFetch(url);
      const { pathname, searchParams } = new URL(url, 'http://test.invalid');
      const origin = searchParams.get('origin');
      const teamsFromOrigin = summaries.filter((team) => origin === null || team.origin_node === origin);
      const recent = Number(searchParams.get('recent_members'));
      if (pathname === TEAM_BATCHES.AgentLivePage[1]) {
        const projectId = searchParams.get('project_id');
        const active = teamsFromOrigin.filter((team) => team.status === 'active' &&
          (projectId === null || team.project_id === projectId));
        return { success: true, data: active.map(({ id, name, created_at, agents }) => ({
          id, name, created_at, agent_count: agents.length,
          leader_count: agents.filter((item) => item.role === 'leader').length, agents: listedMembers(agents, recent),
        })) };
      }
      throw new Error('No test response for ' + url);
    } },
    '@/api/teams': { useTeamNames: () => snapshot({ data: teams, total: teams.length }, options.teamsError) },
    '@/api/projects': { useProjects: () => snapshot({ data: projects }, options.projectsError),
      useProjectBriefs: () => snapshot(new Map(), options.projectsError) },
    '@/api/events': { useEvents: (filters) => {
      apiCalls.push(filters);
      return snapshot({ data: options.events ?? [] });
    } },
    '@/stores/websocket': { useWSStore: (select) => {
      const value = { connected: false, events: [] };
      return select ? select(value) : value;
    } },
    '@/api/analytics': {
      useToolUsage: () => snapshot([{ tool_name: 'Bash', count: 30 }]),
      // Same envelope as GET /api/analytics/agent-productivity.
      useAgentProductivity: () => snapshot({ success: true, data: [], total: 0, total_activities: 0, limit: 20, offset: 0 }),
      useActivityTimeline: () => snapshot([]),
    },
    ...options.mocks,
  };
  const cache = new Map();
  function load(path) {
    let absolute = path.startsWith('@/') ? resolve(SRC, path.slice(2)) : resolve(SRC, path);
    absolute = ['', '.ts', '.tsx', '/index.ts'].map((suffix) => absolute + suffix).find(existsSync);
    assert.ok(absolute, `Missing source: ${path}`);
    if (cache.has(absolute)) return cache.get(absolute).exports;
    const output = ts.transpileModule(readFileSync(absolute, 'utf8'), {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
    }).outputText;
    const module = { exports: {} };
    cache.set(absolute, module);
    new Function('require', 'module', 'exports', output)((name) => {
      if (name in mocks) return mocks[name];
      if (name.startsWith('@/components/ui/')) return ui;
      if (name.startsWith('@/')) return load(name);
      if (name.startsWith('.')) {
        const target = resolve(dirname(absolute), name);
        const alias = '@/' + target.slice(SRC.length);
        return alias in mocks ? mocks[alias] : load(target);
      }
      return require(name);
    }, module, module.exports);
    return module.exports;
  }
  translations = load('i18n/zh.ts').zh;
  function render(path, component) {
    stateIndex = 0;
    return renderToStaticMarkup(React.createElement(load(path)[component]));
  }
  async function renderTeamBatch(component) {
    const path = `pages/${component}.tsx`;
    const [key, endpoint] = TEAM_BATCHES[component];
    const from = queries.length;
    render(path, component);
    const batches = queries.slice(from).filter(({ queryKey, enabled }) => queryKey[0].startsWith('team-') && enabled !== false);
    assert.ok(batches.some(({ queryKey }) => queryKey[0] === key), `Missing batch query ${key}`);
    const before = apiCalls.length;
    for (const query of batches) {
      batchData.set(query.queryKey[0], await query.queryFn({ signal: new AbortController().signal }));
    }
    assert.ok(apiCalls.slice(before).every((url) => new URL(url, 'http://test.invalid').pathname === endpoint));
    return render(path, component);
  }
  return { load, queries, apiCalls, t: translations, render, renderTeamBatch };
}

test('analytics queries send identical project/team scope for every chart', async () => {
  const h = harness({ apiFetch: async () => ({ success: true, data: [] }) });
  const api = h.load('api/analytics.ts');
  api.useToolUsage('team-one', 'project-one');
  api.useAgentProductivity('team-one', 'project-one');
  api.useActivityTimeline('team-one', 24, 'project-one');
  assert.equal(h.queries.length, 3);
  await Promise.all(h.queries.map((query) => query.queryFn()));
  for (const value of h.apiCalls) {
    const url = new URL(value, 'http://test.invalid');
    assert.equal(url.searchParams.get('team_id'), 'team-one');
    assert.equal(url.searchParams.get('project_id'), 'project-one');
    assert.ok(!url.pathname.includes('team-overview'));
  }
});

test('event family selection uses dotted type_prefix and preserves exact-type callers', async () => {
  const h = harness({ search: 'type=cc', apiFetch: async () => ({ data: [], total: 0 }) });
  h.render('components/events/EventFeed.tsx', 'EventFeed');
  assert.equal(h.apiCalls[0].type_prefix, 'cc.');
  assert.equal(h.apiCalls[0].type, undefined);
  const api = h.load('api/events.ts');
  api.useEvents({ type_prefix: 'cc.', project_id: 'project-one' });
  await h.queries.at(-1).queryFn();
  assert.match(h.apiCalls.at(-1), /type_prefix=cc\./);
  assert.ok(!new URL(h.apiCalls.at(-1), 'http://test.invalid').searchParams.has('type'));
  api.useEvents({ type: 'task.failed' });
  await h.queries.at(-1).queryFn();
  assert.equal(new URL(h.apiCalls.at(-1), 'http://test.invalid').searchParams.get('type'), 'task.failed');
});

test('settings shows the service as it reports itself, offers no example values, and scopes the model to Claude Code', () => {
  const h = harness({ queryResult: (query) => ({ isLoading: false, error: null,
    data: query.queryKey[0] === 'health' ? { status: 'ok', version: '9.9.9-test', db_path: '/data/aiteam.db' } : undefined }) });
  const html = h.render('pages/SettingsPage.tsx', 'SettingsPage');
  assert.ok(html.includes('v9.9.9-test'));
  assert.ok(html.includes('/data/aiteam.db'));
  assert.ok(!html.includes('v1.6.2'));
  // Nothing on the page stands for a setting it does not keep.
  assert.doesNotMatch(html, /演示|PostgreSQL|Redis|redis:\/\//);
  assert.ok(html.includes(h.t.settings.modelTitle));
  assert.ok(h.t.settings.modelScope.includes('Codex'));
  assert.ok(h.queries.some((q) => q.queryKey[0] === 'health'));
});

test('failed health version is visible instead of a fabricated version', () => {
  const h = harness({ queryResult: (query) => ({ isLoading: false,
    error: query.queryKey[0] === 'health' ? new Error('health unavailable') : null }) });
  const html = h.render('pages/SettingsPage.tsx', 'SettingsPage');
  assert.ok(html.includes('health unavailable'));
  assert.ok(html.includes(h.t.settings.unreadable));
  assert.ok(!html.includes('v1.6.2'));
});

test('generic leader names are readable and missing harness is not inferred as CC', () => {
  const h = harness();
  const { readableAgentName, readableHarness } = h.load('lib/agentPresentation.ts');
  const root = agent('root', 'team-one', { name: 'cc-leader', role: 'leader', session_id: '01a066a0-rest', harness: null });
  assert.equal(readableAgentName(root, 'Main session', 'Unnamed'), 'Main session · 01a066a0');
  assert.equal(readableHarness(root.harness, 'Unlabelled'), 'Unlabelled');
  assert.equal(readableHarness('codex', 'Unlabelled'), 'Codex');
  assert.equal(readableAgentName({ ...root, name: 'Human name' }, 'Main session', 'Unnamed'), 'Human name');
});

test('leader provenance uses harness enum and native member names are not replaced by task labels', () => {
  const { agentKindLabel, readableMemberName } = harness().load('lib/agentPresentation.ts');
  assert.equal(agentKindLabel({ role: 'leader', harness: 'codex' }, 'Unknown'), 'Codex Leader');
  assert.equal(agentKindLabel({ role: 'leader', harness: 'claude-code' }, 'Unknown'), 'Claude Leader');
  assert.equal(agentKindLabel({ role: 'leader', name: 'codex-session', harness: null }, 'Unknown'), 'Unknown');
  for (const name of ['Sagan', 'Poincare', 'Ohm', 'Russell']) {
    const member = { name, role: 'reviewer', harness: 'codex' };
    assert.equal(readableMemberName(member, 'task-template', 'Leader', 'Unnamed'), name);
    assert.equal(agentKindLabel(member, 'Unknown'), 'Codex');
  }
});

test('AgentLive current area contains only busy agents grouped under their team', async () => {
  const teams = [team('root-team')];
  const h = harness({ teams, summaries: [summaryTeam(teams[0], [
    agent('root', 'root-team', { role: 'leader', harness: 'codex', name: 'Main root' }),
    agent('child', 'root-team', { harness: 'codex', name: 'Sagan', role: 'reviewer', current_task: 'Review task' }),
    agent('waiting', 'root-team', { name: 'WAITING_SHOULD_NOT_RENDER', status: 'waiting' }),
    agent('closed', 'root-team', { name: 'OFFLINE_SHOULD_NOT_RENDER', status: 'offline' }),
  ])] });
  const html = await h.renderTeamBatch('AgentLivePage');
  assert.ok(html.includes('data-team-id="root-team"'));
  assert.ok(html.includes('Codex Leader'));
  assert.ok(html.includes('Sagan') && html.includes('reviewer') && html.includes('Review task'));
  assert.ok(!html.includes('WAITING_SHOULD_NOT_RENDER'));
  assert.ok(!html.includes('OFFLINE_SHOULD_NOT_RENDER'));
  assert.ok(!html.includes('TUI') && !html.includes('vscode'));
});

test('sections of members not at work show the real count and say how many are left out', async () => {
  const teams = [team('busy-team')];
  const past = Array.from({ length: 60 }, (_, i) => agent(`past-${i}`, teams[0].id, {
    name: `PAST_${i}`, status: 'offline', last_active_at: new Date(Date.UTC(2026, 8, 1, 0, i)).toISOString(),
  }));
  const options = { teams, summaries: [summaryTeam(teams[0], [agent('worker', teams[0].id), ...past])] };
  const folded = await harness(options).renderTeamBatch('AgentLivePage');
  const h = harness({ ...options, state: [true] });
  const opened = await h.renderTeamBatch('AgentLivePage');
  assert.ok(folded.includes(h.t.agentLive.dormantSection(60)) && opened.includes(h.t.agentLive.dormantSection(60)));
  assert.ok(!folded.includes('PAST_'));
  assert.ok(opened.includes('>PAST_59<') && !opened.includes('>PAST_9<'), 'the latest fifty');
  assert.ok(opened.includes(h.t.common.membersNotListed(10)));
});

test('current work requires valid evidence newer than fifteen minutes and folds stale busy records', async () => {
  const now = Date.now();
  const teams = [team('freshness-team')];
  const records = [
    agent('fresh-leader', teams[0].id, { role: 'leader', harness: 'codex', name: 'Codex Leader',
      last_active_at: new Date(now - 60_000).toISOString() }),
    agent('old-leader', teams[0].id, { role: 'leader', name: 'STALE_BUSY_LEADER',
      last_active_at: new Date(now - 11 * 60 * 60_000).toISOString() }),
    agent('old-member', teams[0].id, { name: 'STALE_BUSY_MEMBER',
      last_active_at: new Date(now - 15 * 60_000).toISOString() }),
    agent('future', teams[0].id, { name: 'FUTURE_WORK', last_active_at: new Date(now + 60_000).toISOString() }),
    agent('unknown', teams[0].id, { name: 'UNKNOWN_WORK', last_active_at: null }),
    agent('invalid', teams[0].id, { name: 'INVALID_WORK', last_active_at: 'not-a-time' }),
    agent('waiting', teams[0].id, { name: 'WAITING_WORK', status: 'waiting' }),
  ];
  const options = { teams, summaries: [summaryTeam(teams[0], records)] };
  const h = harness(options);
  const html = await h.renderTeamBatch('AgentLivePage');
  assert.ok(html.includes('Codex Leader'));
  for (const record of records.slice(1)) assert.ok(!html.includes(record.name), record.name);
  assert.ok(!html.includes('Codex Leader · Codex Leader'));
  const expanded = await harness({ ...options, state: [true] }).renderTeamBatch('AgentLivePage');
  assert.ok(expanded.includes('STALE_BUSY_LEADER') && expanded.includes('WAITING_WORK'));
  assert.equal(records[1].status, 'busy');

  const { isFreshWorking } = h.load('lib/agentPresentation.ts');
  assert.equal(isFreshWorking({ status: 'busy', last_active_at: new Date(now).toISOString() }, now), true);
  assert.equal(isFreshWorking({ status: 'busy', last_active_at: new Date(now - 899_999).toISOString() }, now), true);
  assert.equal(isFreshWorking({ status: 'busy', last_active_at: new Date(now - 900_000).toISOString() }, now), false);
  assert.equal(isFreshWorking({ status: 'busy', last_active_at: new Date(now + 1).toISOString() }, now), false);
  assert.equal(isFreshWorking({ status: 'busy', last_active_at: undefined }, now), false);
});

test('Agent Live keeps its order when a refresh brings other activity: sessions as they started, the leader, then as sent out', async () => {
  const now = Date.now();
  const at = (minutesAgo) => new Date(now - minutesAgo * 60_000).toISOString();
  const later = { ...team('later-session'), created_at: '2026-09-10T12:00:00Z' };
  const earlier = { ...team('earlier-session'), created_at: '2026-09-10T09:00:00Z' };
  const sameStart = { ...team('a-same-start'), created_at: '2026-09-10T12:00:00Z' };
  /** The members of the three sessions; `recent` is who moved last. */
  const members = (recent) => [
    agent('late-lead', later.id, { role: 'leader', name: 'LATE_LEAD', created_at: '2026-09-10T12:00:00Z', last_active_at: at(recent === 'late' ? 0 : 9) }),
    agent('late-sent-second', later.id, { name: 'LATE_SECOND', created_at: '2026-09-10T12:20:00Z', last_active_at: at(recent === 'late' ? 1 : 8) }),
    agent('late-sent-first', later.id, { name: 'LATE_FIRST', created_at: '2026-09-10T12:10:00Z', last_active_at: at(5) }),
    // Sent out at the same instant: the id decides.
    agent('late-tie-b', later.id, { name: 'LATE_TIE_B', created_at: '2026-09-10T12:30:00Z', last_active_at: at(recent === 'late' ? 2 : 7) }),
    agent('late-tie-a', later.id, { name: 'LATE_TIE_A', created_at: '2026-09-10T12:30:00Z', last_active_at: at(6) }),
    agent('early-lead', earlier.id, { role: 'leader', name: 'EARLY_LEAD', created_at: '2026-09-10T09:00:00Z', last_active_at: at(recent === 'early' ? 0 : 9) }),
    agent('same-start-member', sameStart.id, { name: 'SAME_START', created_at: '2026-09-10T12:05:00Z', last_active_at: at(4) }),
  ];
  const render = async (recent) => {
    const teams = [later, earlier, sameStart];
    const all = members(recent);
    return harness({ teams, summaries: teams.map((item) => summaryTeam(item, all.filter((m) => m.team_id === item.id))) })
      .renderTeamBatch('AgentLivePage');
  };
  const order = (html) => ({
    groups: [...html.matchAll(/data-team-id="([^"]+)"/g)].map((match) => match[1]),
    members: [...html.matchAll(/>(LATE_\w+|EARLY_LEAD|SAME_START)</g)].map((match) => match[1]),
  });
  const first = order(await render('late'));
  assert.deepEqual(first, {
    // Two sessions that started at once go by id.
    groups: ['earlier-session', 'a-same-start', 'later-session'],
    members: ['EARLY_LEAD', 'SAME_START', 'LATE_LEAD', 'LATE_FIRST', 'LATE_SECOND', 'LATE_TIE_A', 'LATE_TIE_B'],
  });
  // Thirty seconds on, the other session moved last: nothing moves on the page.
  assert.deepEqual(order(await render('early')), first);
});

test('a member card says what it is on and its latest step; "no task" only when neither is known', async () => {
  const now = Date.now();
  const step = (tool, target) => ({ tool, target, at: new Date(now - 3 * 60_000).toISOString() });
  const teams = [team('cards')];
  const h = harness({ teams, summaries: [summaryTeam(teams[0], [
    agent('tasked', 'cards', { name: 'TASKED', current_task: 'Fix the wall', dispatch_title: 'Sent to fix', last_step: step('Bash', 'npm test') }),
    agent('sent', 'cards', { name: 'SENT', dispatch_title: 'Write the design', last_step: step('Edit', '/repo/src/pages/AgentLivePage.tsx') }),
    agent('codex', 'cards', { name: 'CODEX', harness: 'codex', dispatch_title: 'reviewer', last_step: step('mcp__ai-team-os__task_memo_add', 'progress') }),
    agent('stepped', 'cards', { name: 'STEPPED', last_step: step('Read', '/repo/README.md') }),
    agent('bare', 'cards', { name: 'BARE' }),
  ])] });
  const html = await h.renderTeamBatch('AgentLivePage');
  const card = (name) => html.match(new RegExp(`<div class="d-member[^"]*"[^>]*>(?:(?!<div class="d-member).)*>${name}<(?:(?!<div class="d-member).)*`, 's'))[0];
  const text = (name) => card(name).replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ');
  const { doing } = h.t.desk;
  const ago = h.t.analytics.timeMinutesAgo(3);
  // A task on the wall comes first, its dispatch is not repeated.
  assert.match(text('TASKED'), new RegExp(`Fix the wall ${doing.run} npm test · ${ago}`));
  assert.ok(!text('TASKED').includes('Sent to fix'));
  // Without a task: what it was sent to do, then the file it edited (the whole path on hover).
  assert.match(text('SENT'), new RegExp(`Write the design ${doing.edit} AgentLivePage.tsx · ${ago}`));
  assert.ok(card('SENT').includes(`title="${doing.edit} /repo/src/pages/AgentLivePage.tsx"`));
  // A tool with no plain word goes by its own name.
  assert.match(text('CODEX'), new RegExp(`reviewer task_memo_add progress · ${ago}`));
  assert.match(text('STEPPED'), new RegExp(`${doing.read} README.md · ${ago}`));
  for (const name of ['TASKED', 'SENT', 'CODEX', 'STEPPED']) assert.ok(!text(name).includes(h.t.agentLive.cardNoTask), name);
  assert.ok(text('BARE').includes(h.t.agentLive.cardNoTask));
});

test('a long step gives way in what it acted on and in a long tool name, never in how long ago; the whole step on hover', async () => {
  // Given a member whose latest step is a pytest run over two long test paths, and one whose latest step is an MCP tool of a long name
  const command = 'python3 -m pytest tests/unit/api/test_dashboard_teams.py tests/unit/api/test_execution_lanes_e2e.py -n auto -q';
  const at = new Date(Date.now() - 3 * 60_000).toISOString();
  const teams = [team('long')];
  const h = harness({ teams, summaries: [summaryTeam(teams[0], [
    agent('long', 'long', { name: 'LONG', dispatch_title: 'Run the tests', last_step: { tool: 'Bash', target: command, at } }),
    agent('mcp', 'long', { name: 'MCP', dispatch_title: 'Ask for reviews',
      last_step: { tool: 'mcp__ai-team-os__ecosystem_deep_review_request_batch', target: 'repos=12', at } }),
  ])] });
  // When their cards are drawn
  const html = (await h.renderTeamBatch('AgentLivePage')).replace(/<!-- -->/g, '');
  const lines = [...html.matchAll(/<small class="d-step" title="([^"]*)">(.*?)<\/small>/gs)];
  assert.equal(lines.length, 2, 'each step has a line of its own');
  // Then the step, what it acted on and how long ago sit side by side: the first two may be cut, the whole step on hover
  const parts = lines.map(([, hover, line]) => {
    const [, doing, target, when] = line.match(/^<span class="cut tool">(.*?)<\/span><span class="cut target">(.*?)<\/span><span>(.*)<\/span>$/s) ?? [];
    assert.ok(when?.includes(h.t.analytics.timeMinutesAgo(3)), line);
    return { hover, doing, target };
  });
  assert.deepEqual(parts, [
    { hover: `${h.t.desk.doing.run} ${command}`, doing: h.t.desk.doing.run, target: command },
    { hover: 'ecosystem_deep_review_request_batch repos=12', doing: 'ecosystem_deep_review_request_batch', target: 'repos=12' },
  ]);
  // And how long ago keeps its width: everything else on the line can shrink, the tool's name to half of it (live-pages.browser.py measures it)
  const css = readFileSync(resolve(SRC, 'components/desk/pages.css'), 'utf8');
  assert.match(css, /^\.d-step > \* \{ flex: none; white-space: nowrap; \}\n\.d-step > \.tool \{ max-width: 50%; \}\n\.d-step > \.target \{ flex-shrink: 1; \}$/m);
});

test('workflow network errors reject instead of being converted to empty lists', async () => {
  const h = harness({ apiFetch: async () => { throw new Error('network unavailable'); } });
  const api = h.load('api/workflows.ts');
  api.useWorkflows();
  await assert.rejects(h.queries.at(-1).queryFn, /network unavailable/);
  api.useWorkflowAgents('wf-test');
  await assert.rejects(h.queries.at(-1).queryFn, /network unavailable/);
});

test('prompt request errors do not render zero success states', () => {
  const prompt = harness({ queryResult: () => ({ isLoading: false, error: new Error('prompt unavailable') }) });
  const html = prompt.render('pages/PromptsPage.tsx', 'PromptsPage');
  assert.ok(html.includes('role="alert"'));
  assert.ok(html.includes('prompt unavailable'));
  assert.ok(!html.includes('>0</p>'));
});

test('every sidebar page has its own header title', () => {
  const h = harness();
  const { pageTitle } = h.load('components/layout/Header.tsx');
  const nav = h.t.nav;
  const expected = {
    '/': nav.overview, '/projects': nav.projects, '/projects/p1': nav.projects, '/sessions/s1': nav.projects,
    '/tasks': nav.tasks,
    '/events': nav.events, '/meetings/m1': nav.meetings, '/agents': nav.agents,
    '/agent-live': nav.agentLive, '/reports': nav.reports, '/briefings': nav.briefings,
    '/workflows/wf1': nav.workflows, '/prompts': nav.prompts,
    '/ecosystem/batches/b1': nav.ecosystem, '/assets': nav.workflowAssets,
    // The two faces of usage share one title; the switch on the page tells them apart.
    '/usage/accounts': nav.usage, '/usage/overview': nav.usage,
    '/settings': nav.settings,
  };
  for (const [path, title] of Object.entries(expected)) assert.equal(pageTitle(path, nav), title, path);
  // Every entry of the navigation is covered.
  const { MAIN_NAV, MORE_NAV, SETTINGS_NAV } = h.load('components/layout/navigation.ts');
  for (const { path } of [...MAIN_NAV, ...MORE_NAV, SETTINGS_NAV]) {
    assert.ok(path === '/' || pageTitle(path, nav) !== nav.overview, `no title for ${path}`);
  }
});
