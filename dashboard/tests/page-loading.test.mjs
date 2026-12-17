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
function harness({ answers = {}, state = [], lang = 'zh' } = {}) {
  const queries = [];
  const urls = [];
  let translations;
  let stateIndex = 0;
  const ui = new Proxy({}, { get: () => ({ children, render }) => React.createElement('div', {}, render ?? null, children) });
  const mocks = {
    react: { ...React, useState: (initial) => [state[stateIndex++] ?? (typeof initial === 'function' ? initial() : initial), () => {}] },
    'react-router-dom': { Link: ({ children, to }) => React.createElement('a', { href: to }, children),
      useLocation: () => ({ pathname: '/agents/live' }), useNavigate: () => () => {} },
    'lucide-react': new Proxy({}, { get: () => () => null }),
    '@tanstack/react-query': {
      keepPreviousData: (previous) => previous,
      useQuery: (query) => {
        queries.push(query);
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
  assert.deepEqual(await h.requests(), ['/api/projects', '/api/projects/briefs?limit=200']);
  assert.ok(html.indexOf('Project 7<') < html.indexOf('Project 0<'), 'the active project comes first');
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
  assert.match(app, /<Route path="\*" element={<NotFoundPage \/>} \/>/);
});
