// What a page asks the service for when it opens: a bounded number of requests, however
// many teams and projects there are, and no code of the pages that are not open.
import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { dirname, resolve } from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

const require = createRequire(import.meta.url);
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');
const ts = require('typescript');
const SRC = fileURLToPath(new URL('../src/', import.meta.url));

/** Render one component with every query recorded; `answers` by first key part (or the whole key, joined). */
function harness({ answers = {}, state = [], lang = 'zh', health = { data: { contract: { current: 99 } } } } = {}) {
  const queries = [];
  const urls = [];
  let translations;
  let stateIndex = 0;
  const ui = new Proxy({}, { get: () => ({ children, render }) => React.createElement('div', {}, render ?? null, children) });
  const mocks = {
    react: { ...React, useState: (initial) => [state[stateIndex++] ?? (typeof initial === 'function' ? initial() : initial), () => {}] },
    'react-router-dom': { Link: ({ children, to }) => React.createElement('a', { href: to }, children),
      useLocation: () => ({ pathname: '/agents/live' }), useNavigate: () => () => {},
      Outlet: () => React.createElement('main', {}, 'THE_PAGE') },
    'lucide-react': new Proxy({}, { get: () => () => null }),
    '@tanstack/react-query': {
      keepPreviousData: (previous) => previous,
      useQuery: (query) => {
        queries.push(query);
        if (query.queryKey[0] === 'health') return { data: undefined, isPending: !health.data, failureCount: 0, ...health };
        const answer = answers[query.queryKey.join('/')] ?? answers[query.queryKey[0]];
        return { data: answer && query.select ? query.select(answer) : answer, error: null, isLoading: false };
      },
      useInfiniteQuery: () => ({ data: undefined, isLoading: false }),
      useMutation: () => ({ mutate() {}, reset() {}, isPending: false }),
      useQueryClient: () => ({ invalidateQueries() {} }),
    },
    '@/api/client': { apiFetch: async (url) => { urls.push(url); return { data: [], total: 0 }; } },
    '@/i18n': { useT: () => translations, useLang: () => lang },
  };
  const cache = new Map();
  function load(path) {
    const absolute = ['', '.ts', '.tsx', '/index.ts'].map((suffix) => resolve(SRC, path) + suffix).find(existsSync);
    assert.ok(absolute, `Missing source: ${path}`);
    if (cache.has(absolute)) return cache.get(absolute).exports;
    const output = ts.transpileModule(readFileSync(absolute, 'utf8'), { compilerOptions: {
      module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX,
    } }).outputText;
    const module = { exports: {} };
    cache.set(absolute, module);
    new Function('require', 'module', 'exports', output)((name) => {
      if (name in mocks) return mocks[name];
      if (name.startsWith('@/components/ui/')) return ui;
      if (name.startsWith('@/')) return load(name.slice(2));
      if (name.startsWith('.')) {
        const target = resolve(dirname(absolute), name).slice(SRC.length);
        return mocks[`@/${target}`] ?? load(target);
      }
      return require(name);
    }, module, module.exports);
    return module.exports;
  }
  translations = load(`i18n/${lang}.ts`)[lang];
  return {
    t: translations,
    load,
    queries,
    render(path, name) {
      stateIndex = 0;
      return renderToStaticMarkup(React.createElement(load(path)[name]));
    },
    /** The URLs the enabled queries of the rendered page fetch. */
    async requests() {
      for (const query of queries.filter(({ enabled }) => enabled !== false)) {
        await query.queryFn({ signal: new AbortController().signal });
      }
      return [...new Set(urls)].sort();
    },
  };
}

const many = (count, row) => ({ data: Array.from({ length: count }, (_, i) => row(i)), total: count });
const projects = many(30, (i) => ({ id: `p${i}`, name: `Project ${i}`, root_path: `/p${i}`, created_at: '2026-09-10T10:00:00Z' }));
const teamNames = { ...many(200, (i) => ({ id: `t${i}`, name: `team-${i}`, project_id: 'p1', status: 'active' })), total: 1525 };

test('the meetings page reads one page of meetings, not one list per team', async () => {
  const h = harness({ answers: { projects, 'team-names': teamNames, meetings: {
    data: [{ id: 'm1', team_id: 't1', topic: 'Running meeting', status: 'active', participants: [], created_at: '2026-09-10T10:00:00Z' }],
    total: 95, by_status: { active: 1, concluded: 94 },
  } } });
  const html = h.render('pages/MeetingsPage.tsx', 'MeetingsPage');
  assert.deepEqual(await h.requests(), ['/api/meetings?limit=60&offset=0', '/api/projects', '/api/teams/dashboard/names']);
  assert.ok(html.includes('Running meeting'));
  assert.ok(html.includes(h.t.meetings.all(95)) && html.includes(h.t.meetings.concluded(94)), 'counts over every page');
  assert.ok(html.includes(h.t.common.next), 'the rest is a page away');
  assert.ok(html.includes(h.t.common.teamsNotListed(1325)));
});

test('the projects page reads every row from one answer', async () => {
  const brief = (i) => ({ project_id: `p${i}`, status: i === 7 ? 'active' : 'inactive', active_teams: 0, pending_tasks: 3,
    running_tasks: 0, open_tasks: 3, completed_tasks: 1, last_activity_at: null, top_tasks: [] });
  const h = harness({ answers: { projects, 'projects/briefs': many(30, brief) } });
  const html = h.render('pages/ProjectsPage.tsx', 'ProjectsPage');
  assert.deepEqual(await h.requests(), ['/api/projects', '/api/projects/briefs']);
  assert.ok(html.indexOf('Project 7<') < html.indexOf('Project 0<'), 'the active project comes first');
});

test('a project or page of meetings not fetched is unknown, not idle or zero', () => {
  for (const lang of ['zh', 'en']) {
    const list = harness({ lang, answers: { projects, 'projects/briefs': { data: [], total: 0 } } });
    const html = list.render('pages/ProjectsPage.tsx', 'ProjectsPage');
    assert.ok(!html.includes(list.t.projects.statusInactive) && html.includes(list.t.common.notLoaded));
    const rooms = harness({ lang, answers: { projects, 'team-names': teamNames } });
    const page = rooms.render('pages/MeetingsPage.tsx', 'MeetingsPage');
    assert.ok(page.includes(rooms.t.meetings.all('--')) && !page.includes(rooms.t.meetings.all(0)));
    const overview = harness({ lang, answers: { projects, 'team-dashboard-summary': { data: [], totals: { team_count: 3 } } } });
    const cards = overview.render('pages/DashboardPage.tsx', 'DashboardPage');
    assert.ok(cards.includes(overview.t.dashboard.taskProgress('--', '--')) && !cards.includes('>0%<'));
  }
});

test('pushed and stored events are one list by time, and the limit cuts its oldest', () => {
  const at = (second) => new Date(Date.UTC(2026, 8, 10, 10, 0, second)).toISOString();
  const stored = Array.from({ length: 50 }, (_, i) => ({
    id: `stored-${i}`, type: 'cc.tool_use', source: 'session', data: {}, timestamp: at(50 - i) }));
  // Pushed only, never stored: one from before every stored event, one in the middle, one after.
  const pushed = [['pushed.newest', 55], ['pushed.middle', 25], ['pushed.oldest', 0]]
    .map(([type, second]) => ({ type, source: 'push', data: {}, timestamp: at(second) }));
  const h = harness({ answers: { projects, events: { data: stored, total: 50 } } }); // the page starts at 50 rows
  const { useWSStore } = h.load('stores/websocket.ts');
  pushed.toReversed().forEach((event) => useWSStore.getInitialState().events.unshift(event));
  const html = h.render('pages/EventsPage.tsx', 'EventsPage');
  const shown = [...html.matchAll(/pushed\.\w+|cc\.tool_use/g)].map(([type]) => type);
  assert.equal(shown.length, 50);
  assert.equal(shown[0], 'pushed.newest', 'a newer stored event does not push it down, nor an old push a new event out');
  assert.equal(shown.indexOf('pushed.middle'), 26);
  assert.ok(!shown.includes('pushed.oldest'));
});

test('a service from before this update is named instead of pages it cannot answer', () => {
  const gate = (health) => harness({ health });
  for (const lang of ['zh', 'en']) {
    for (const data of [{ version: '1.0.0' }, { contract: { current: 7 } }]) {
      const h = harness({ lang, health: { data } });
      const html = h.render('components/shared/NeedsCurrentService.tsx', 'NeedsCurrentService');
      assert.ok(html.includes(h.t.oldService.title) && html.includes('aiteam service restart'));
      assert.ok(!html.includes('THE_PAGE'));
      assert.ok(h.queries[0].refetchInterval({ state: { data } }) > 0, 'it comes back once the service is restarted');
    }
  }
  const current = { contract: { current: 8 } };
  const h = gate({ data: current });
  assert.ok(h.render('components/shared/NeedsCurrentService.tsx', 'NeedsCurrentService').includes('THE_PAGE'));
  assert.equal(h.queries[0].refetchInterval({ state: { data: current } }), false);
  // Not answered yet: wait. No answer at all: the page shows its own errors.
  assert.ok(!gate({}).render('components/shared/NeedsCurrentService.tsx', 'NeedsCurrentService').includes('THE_PAGE'));
  assert.ok(gate({ failureCount: 1 }).render('components/shared/NeedsCurrentService.tsx', 'NeedsCurrentService').includes('THE_PAGE'));
});

test("an old service's answer of every team is narrowed to the project's active ones", () => {
  const team = (id, project_id, status) => ({ id, name: id, project_id, status });
  const everything = { data: [team('mine', 'p1', 'active'), team('finished', 'p1', 'completed'), team('other', 'p2', 'active')] };
  const h = harness({ answers: { teams: everything } });
  assert.deepEqual(h.load('api/teams.ts').useActiveTeams('p1').data.map(({ id }) => id), ['mine']);
});

test('the task page asks for team names only once the new-task dialog is open', async () => {
  const names = '/api/teams/dashboard/names?project_id=p0';
  const closed = harness({ answers: { projects } });
  closed.render('pages/TasksPage.tsx', 'TasksPage');
  assert.ok(!(await closed.requests()).includes(names));
  // State in order: project, filter, opened task, dialog.
  const opened = harness({ answers: { projects }, state: ['', 'all', null, true] });
  opened.render('pages/TasksPage.tsx', 'TasksPage');
  assert.ok((await opened.requests()).includes(names));
  // A service from before the pages has no such endpoint; one that has not answered may not either.
  for (const health of [{ data: { contract: { current: 7 } } }, {}]) {
    const old = harness({ answers: { projects }, state: ['', 'all', null, true], health });
    old.render('pages/TasksPage.tsx', 'TasksPage');
    assert.ok(!(await old.requests()).includes(names));
  }
});

test('an address without a page says so and leads back to the overview', () => {
  for (const lang of ['zh', 'en']) {
    const h = harness({ lang });
    const html = h.render('components/shared/NotFoundPage.tsx', 'NotFoundPage');
    assert.ok(html.includes(h.t.notFound.title) && html.includes('/agents/live'), html);
    assert.ok(html.includes('href="/"') && html.includes(h.t.notFound.back));
  }
});

test('every page loads its code when it is opened, and any other address has the not-found page', () => {
  const app = readFileSync(resolve(SRC, 'App.tsx'), 'utf8');
  assert.doesNotMatch(app, /^import .* from '@\/pages\//m);
  const loaded = new Set([...app.matchAll(/import\('@\/pages\/(\w+)'\)/g)].map(([, name]) => name));
  for (const [, component] of app.matchAll(/<ErrorBoundary><(\w+) \/>/g)) {
    assert.match(app, new RegExp(`^const ${component} = page\\(`, 'm'), component);
  }
  assert.ok(loaded.size > 20);
  const gated = app.match(/<Route element={<NeedsCurrentService \/>}>([\s\S]*?)\n {14}<\/Route>/)[1];
  assert.deepEqual([...gated.matchAll(/<ErrorBoundary><(\w+)/g)].map(([, name]) => name).sort(), [
    'AgentLivePage', 'AnalyticsPage', 'DashboardPage', 'FailuresPage', 'MeetingsPage', 'ProjectDetailPage', 'ProjectsPage']);
  assert.match(app, /<Route path="\*" element={<NotFoundPage \/>} \/>/);
});
