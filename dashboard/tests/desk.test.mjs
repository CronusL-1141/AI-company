// The watch desk: the frame every page sits in (navigation and the sessions at work) and the
// overview on it, both drawn from one answer of GET /api/overview.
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

const NOW = Date.now();
const iso = (minutesAgo) => new Date(NOW - minutesAgo * 60_000).toISOString();

/** Render with every query answered from `answers` (by first key part); `overview` is what GET /api/overview said. */
function harness({ overview, overviewState = {}, path = '/', search = '', phone = false, answers = {}, health = 99, node = null } = {}) {
  const queries = [];
  const fetched = [];
  let translations;
  const mocks = {
    'react-router-dom': {
      Link: ({ children, to, className, ...rest }) => React.createElement('a', { href: to, className, ...rest }, children),
      useLocation: () => ({ pathname: path, search }),
      useSearchParams: () => [new URLSearchParams(search), () => {}],
      useMatch: () => null,
      Outlet: () => React.createElement('div', { id: 'the-page' }, 'THE_PAGE'),
    },
    'lucide-react': new Proxy({}, { get: () => () => null }),
    '@tanstack/react-query': {
      useQuery: (query) => {
        queries.push(query);
        if (query.queryKey[0] === 'health') return { data: { contract: { current: health } }, failureCount: 0 };
        if (query.queryKey[0] === 'overview') {
          return { data: overview, isPending: !overview, isError: false, fetchStatus: 'idle', dataUpdatedAt: NOW, ...overviewState };
        }
        return { data: answers[query.queryKey[0]], isPending: false };
      },
      useInfiniteQuery: (query) => {
        queries.push(query);
        const pages = answers[query.queryKey[0]];
        return { data: query.enabled === false || !pages ? undefined : { pages } };
      },
      useQueryClient: () => ({ refetchQueries() {} }),
    },
    '@/i18n': { useT: () => translations, useLang: () => 'zh' },
    '@/api/client': { apiFetch: async (path) => { fetched.push(path); return {}; } },
    '@/hooks/useMedia': { useMedia: () => phone, PHONE: '(max-width: 620px)' },
    '@/hooks/useRealtimeEvents': { useRealtimeEvents: () => ({}) },
    '@/stores/websocket': { useWSStore: (select) => select({ connected: true }) },
    // The machine chosen in the header (null: every one).
    '@/stores/nodeFilter': { useNodeFilter: (select) => select({ node, usageNode: null, setNode() {}, setUsageNode() {} }) },
    '@/components/layout/GlobalSearch': { GlobalSearch: () => null },
    '@/components/sync/NodeFilter': { NodeFilter: () => null },
    '@/components/layout/NoticeBanner': { NoticeBanner: () => null },
  };
  const cache = new Map();
  function load(path) {
    const absolute = ['', '.ts', '.tsx'].map((suffix) => resolve(SRC, path) + suffix).find(existsSync);
    assert.ok(absolute, `Missing source: ${path}`);
    if (cache.has(absolute)) return cache.get(absolute).exports;
    const output = ts.transpileModule(readFileSync(absolute, 'utf8'), { compilerOptions: {
      module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX,
    } }).outputText;
    const module = { exports: {} };
    cache.set(absolute, module);
    new Function('require', 'module', 'exports', output)((name) => {
      if (name.endsWith('.css')) return {};
      if (name in mocks) return mocks[name];
      if (name.startsWith('@/')) return load(name.slice(2));
      if (name.startsWith('.')) {
        const target = resolve(dirname(absolute), name).slice(SRC.length);
        return mocks[`@/${target}`] ?? load(target);
      }
      return require(name);
    }, module, module.exports);
    return module.exports;
  }
  translations = load('i18n/zh.ts').zh;
  return {
    t: translations,
    desk: translations.desk,
    load,
    queries,
    fetched,
    render: (file, name, props = {}) => renderToStaticMarkup(React.createElement(load(file)[name], props)),
  };
}

const project = (id, name, counts = {}) => ({
  project_id: id, name, completed_7d: 0, running: 0, blocked: 0, pending: 0, ...counts,
});
const session = (id, projectId, extra = {}) => ({
  session_id: id, project_id: projectId, harness: 'claude-code', title: null, started_at: iso(30),
  last_active_at: iso(1), leader_id: `leader-${id}`, last_tool: 'Bash', last_tool_running: true,
  subagents_running: 0, subagents_done: 0, folder: null, ...extra,
});
const answer = (extra = {}) => ({
  as_of: iso(0), projects: [], sessions: [], sessions_complete: true, blocked: [], next: [], done: [], ...extra,
});

/** Twelve sessions in three projects, as the service orders them: projects in list order, oldest session first. */
function busyDesk() {
  const projects = [project('p1', 'Shop', { blocked: 1, running: 2 }), project('p2', 'Clinic'),
    project('p3', 'Ledger'), project('p4', 'Photos', { blocked: 2 })];
  const sessions = Array.from({ length: 12 }, (_, i) => session(`s${i}`, `p${(i % 3) + 1}`, { title: `Session ${i}` }))
    .sort((a, b) => a.project_id.localeCompare(b.project_id));
  return answer({ projects, sessions });
}

test('the navigation keeps five pages, puts the twelve others behind "more", and settings at the bottom', () => {
  const h = harness({ overview: answer() });
  const { MAIN_NAV, MORE_NAV, SETTINGS_NAV } = h.load('components/layout/navigation.ts');
  assert.deepEqual(MAIN_NAV.map((item) => item.path), ['/', '/tasks', '/projects', '/reports', '/usage/overview']);
  assert.deepEqual(MAIN_NAV.map((item) => h.desk.nav[item.short]), ['总览', '任务', '项目', '报告', '用量']);
  assert.equal(MORE_NAV.length, 12);
  // Every address the old sidebar had is still an entry, once.
  const before = ['/', '/projects', '/tasks', '/events', '/meetings', '/analytics', '/agents', '/agent-live', '/reports',
    '/briefings', '/workflows', '/failures', '/prompts', '/ecosystem', '/assets', '/usage/overview', '/usage/accounts', '/settings'];
  assert.deepEqual([...MAIN_NAV, ...MORE_NAV, SETTINGS_NAV].map((item) => item.path).sort(), before.sort());

  const closed = h.render('components/layout/DeskRail.tsx', 'DeskRail');
  const nav = closed.match(/<nav class="d-nav"[\s\S]*?<\/nav>/)[0];
  assert.equal([...nav.matchAll(/<a /g)].length, 5);
  assert.match(nav, /<button type="button" class="d-nav-i" aria-expanded="false"><span>更多<\/span><\/button>/);
  assert.match(closed, /<a href="\/settings" class="d-nav-i d-settings"><span>设置<\/span><\/a><\/aside>/);

  // Behind "more", on one of its pages: open by itself, that page marked.
  const inside = harness({ overview: answer(), path: '/failures' }).render('components/layout/DeskRail.tsx', 'DeskRail');
  const more = inside.match(/<div class="d-more">[\s\S]*?<\/div><\/nav>/)[0];
  assert.equal([...more.matchAll(/<a /g)].length, 12);
  assert.match(more, /<a href="\/failures" class="d-nav-i" aria-current="page">/);
});

test('every page is drawn in the frame, and every address of the navigation has a route', () => {
  const app = readFileSync(resolve(SRC, 'App.tsx'), 'utf8');
  const routes = app.match(/<Routes>([\s\S]*)<\/Routes>/)[1].trim();
  // One layout route holds all the others.
  assert.match(routes, /^<Route element={<AppLayout \/>}>[\s\S]*<\/Route>$/);
  assert.equal([...routes.matchAll(/<Route element={<AppLayout \/>}>/g)].length, 1);
  const h = harness({ overview: answer() });
  const { MAIN_NAV, MORE_NAV, SETTINGS_NAV } = h.load('components/layout/navigation.ts');
  for (const { path } of [...MAIN_NAV, ...MORE_NAV, SETTINGS_NAV]) {
    if (path === '/') assert.match(routes, /<Route index element=/);
    else assert.match(routes, new RegExp(`<Route path="${path.slice(1)}" element=`), path);
  }
  const frame = h.render('components/layout/AppLayout.tsx', 'AppLayout');
  assert.match(frame, /^<div class="desk"><aside class="d-side">/);
  assert.match(frame, /<section class="d-sheet measured"><header class="d-top"><h1>总览<\/h1>/);
  assert.ok(frame.includes('<main class="d-scroll"><div id="the-page">THE_PAGE</div></main>'));
  // Every page takes the scheme of the whole document (<html data-scheme>); the frame sets none of its own.
  const tasks = harness({ overview: answer(), path: '/tasks' }).render('components/layout/AppLayout.tsx', 'AppLayout');
  assert.match(tasks, /<aside class="d-side">[\s\S]*<section class="d-sheet">/);
  assert.ok(!frame.includes('data-scheme') && !tasks.includes('data-scheme'));
  // A phone has a tab bar at the bottom instead of the rail.
  const phone = harness({ overview: answer(), phone: true }).render('components/layout/AppLayout.tsx', 'AppLayout');
  assert.ok(!phone.includes('d-side') && phone.includes('<nav class="d-tabbar"'));
});

test('the rail groups the sessions at work by project, marks the stuck ones, and folds the quiet projects', () => {
  const h = harness({ overview: busyDesk(), search: '?session=s4' });
  const rail = h.render('components/layout/DeskRail.tsx', 'DeskRail');
  const groups = [...rail.matchAll(/<section class="d-grp">([\s\S]*?)<\/section>/g)].map(([, group]) => group);
  assert.equal(groups.length, 3);
  assert.match(groups[0], /<a href="\/\?project=p1" class="d-pname"><span class="cut">Shop<\/span><span class="d-tag bad">卡住 1<\/span><\/a>/);
  assert.equal([...groups[0].matchAll(/class="d-run"/g)].length, 4);
  assert.match(rail, /class="d-runs dense"/, 'more than eight sessions: one line each');
  assert.match(rail, /<a href="\/\?session=s4" class="d-run" aria-current="true">/);
  // The quiet project is folded with its stuck count beside it, as there are more than eight sessions.
  assert.match(rail, /aria-expanded="false">1 个项目没在跑<\/button><span class="d-tag bad">卡住 2<\/span>/);
  // Outside the overview nothing is picked.
  const elsewhere = harness({ overview: busyDesk(), path: '/tasks', search: '?session=s4' });
  assert.ok(!elsewhere.render('components/layout/DeskRail.tsx', 'DeskRail').includes('aria-current="true"'));
});

test('a session is named by its title, else the folder it writes in, else the time it was opened', () => {
  const h = harness({ overview: answer() });
  const { deskSessionName } = h.load('lib/agentPresentation.ts');
  const opened = new Date(Date.UTC(2026, 11, 18, 22, 29));
  assert.deepEqual(deskSessionName({ title: ' Checkout ', folder: 'src/import', started_at: opened.toISOString() }),
    { kind: 'title', text: 'Checkout' });
  assert.deepEqual(deskSessionName({ title: '', folder: 'src/import', started_at: opened.toISOString() }),
    { kind: 'folder', text: 'src/import' });
  assert.deepEqual(deskSessionName({ title: null, folder: null, started_at: opened.toISOString() }),
    { kind: 'started', at: opened.toISOString() });
  assert.deepEqual(deskSessionName({ title: null, folder: null, started_at: null }), { kind: 'none' });
  // The clock time is the reader's own.
  const clock = opened.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false });
  const name = (s) => h.render('components/desk/SessionName.tsx', 'SessionName', { session: s });
  assert.equal(name({ title: null, folder: null, started_at: opened.toISOString() }), `<span class="d-anon">${clock} 开的会话</span>`);
  assert.equal(name({ title: null, folder: 'src/import', started_at: null }), '<span class="d-anon">src/import</span>');
  assert.equal(name({ title: 'Checkout', folder: 'src/import', started_at: null }), 'Checkout');
});

test('what a session does is said in a few words, its helpers first', () => {
  const h = harness({ overview: answer() });
  const { sessionDoing, toolDoing, span, ago } = h.load('components/desk/deskModel.ts');
  assert.deepEqual(['Edit', 'Bash', 'Read', 'WebFetch', 'Agent', 'mcp__x__y', null].map(toolDoing),
    ['edit', 'run', 'read', 'look', 'dispatch', 'work', 'work']);
  assert.equal(sessionDoing({ subagents_running: 6, last_tool: 'Bash' }, h.desk), '6 个在做');
  assert.equal(sessionDoing({ subagents_running: 0, last_tool: 'Edit' }, h.desk), '改文件');
  assert.equal(sessionDoing({ subagents_running: null, last_tool: null }, h.desk), '在干活');
  assert.deepEqual([30_000, 52 * 60_000, 3 * 3600_000, 2 * 86_400_000].map((ms) => span(ms, h.desk)),
    ['刚刚', '52 分钟', '3 小时', '2 天']);
  assert.equal(ago(iso(30 * 60), NOW, h.desk), '昨天');
  assert.equal(ago(iso(14), NOW, h.desk), '14 分钟前');
});

test('the overview opens the picked session, else the first one; a phone picks nothing by itself', () => {
  const h = harness({ overview: answer() });
  const { picked } = h.load('components/desk/deskModel.ts');
  const desk = busyDesk();
  assert.deepEqual(picked(desk, { kind: 'session', id: 's4' }, false), { kind: 'session', id: 's4' });
  assert.deepEqual(picked(desk, { kind: 'project', id: 'p4' }, false), { kind: 'project', id: 'p4' });
  assert.deepEqual(picked(desk, { kind: 'session', id: 'gone' }, false), { kind: 'session', id: desk.sessions[0].session_id });
  assert.equal(picked(desk, null, true), null);
  assert.equal(picked(answer({ projects: [project('p1', 'Shop')] }), null, false), null);
});

test('a session picked shows its helpers at work and folds the ones done', () => {
  const helper = (id, state, extra = {}) => ({ agent_id: id, state, title: `Helper ${id}`,
    harness: 'claude-code', last_tool: 'Edit', started_at: iso(9), last_active_at: iso(2), ...extra });
  const overview = answer({ projects: [project('p1', 'Shop')],
    sessions: [session('s1', 'p1', { title: 'Checkout', subagents_running: 2, subagents_done: 1,
      subagents_working: [helper('l0', 'running'), helper('l1', 'idle', { last_tool: 'Bash' })],
      subagents_finished: [helper('l2', 'handed_back')] })] });
  const h = harness({ overview, search: '?session=s1' });
  const html = h.render('pages/DashboardPage.tsx', 'DashboardPage');
  assert.match(html, /<section class="d-pane claude-code"><header>/);
  assert.match(html, /<h2>Checkout<\/h2><p class="d-meta num"><a href="\/\?project=p1" class="to">Shop<\/a><span>Claude Code<\/span><span>2 个在做<\/span><span>30 分钟<\/span><\/p>/);
  const crew = html.match(/<div class="d-crew">([\s\S]*?)<\/div><div class="d-wrapup">/)[1];
  assert.deepEqual([...crew.matchAll(/<span class="cut">([^<]+)<\/span><small class="num">([^<]+)<\/small>/g)].map(([, a, b]) => [a, b]),
    [['Helper l0', '改文件 · 9 分钟'], ['Helper l1', '跑命令 · 9 分钟']]);
  assert.match(html, /aria-expanded="false"><span>已收工 1<\/span>/);
  assert.ok(!h.queries.some((query) => query.queryKey[0] === 'activities' && query.enabled), 'its own steps only without helpers');

  // The helpers come with the overview: no lanes are asked for.
  assert.ok(!h.queries.some((query) => query.queryKey[0] === 'execution'));
  // A session without helpers shows its own last steps instead.
  const steps = { data: [{ id: 'a1', tool_name: 'Edit', input_summary: 'src/pay.ts', timestamp: iso(3) }] };
  const alone = harness({ overview: answer({ projects: [project('p1', 'Shop')], sessions: [session('s1', 'p1')] }),
    answers: { activities: steps } });
  const solo = alone.render('pages/DashboardPage.tsx', 'DashboardPage');
  assert.ok(!alone.queries.some((query) => query.queryKey[0] === 'execution'));
  assert.match(solo, /<ol class="d-log" aria-label="最近几步"><li><time class="num"[^>]*>[^<]+<\/time><b>改文件<\/b><code class="cut">src\/pay.ts<\/code><\/li><\/ol>/);
});

test('a project picked shows its four figures, and a figure not read is a dash, not 0', () => {
  const overview = answer({
    projects: [project('p1', 'Shop', { completed_7d: 7, running: 2, blocked: 1, pending: 4 }),
      project('p2', 'Clinic', { completed_7d: null, running: null, blocked: null, pending: null })],
    blocked: [{ id: 't1', project_id: 'p1', title: 'Refund export', reason: 'which format', blocked_days: 3 }],
    next: [{ id: 't2', project_id: 'p1', title: 'Coupon rules' }],
  });
  const shop = harness({ overview, search: '?project=p1' }).render('pages/DashboardPage.tsx', 'DashboardPage');
  assert.deepEqual([...shop.matchAll(/<dd class="num">([^<]+)<\/dd>/g)].map(([, value]) => value), ['7', '2', '1', '4']);
  assert.match(shop, /<span class="d-pcs" role="img" aria-label="近 7 天做完 7，正在做 2，卡住 1，待办 4">/);
  assert.match(shop, /<strong class="cut">Refund export<\/strong><small class="cut">which format<\/small><\/span><span class="d-tag bad num">3 天<\/span>/);
  assert.match(shop, /<div class="d-next"><strong class="cut">Coupon rules<\/strong><\/div>/);
  assert.match(shop, /<a class="d-btn" href="\/projects\/p1">打开项目<\/a>|<a href="\/projects\/p1" class="d-btn">打开项目<\/a>/);

  const clinic = harness({ overview, search: '?project=p2' }).render('pages/DashboardPage.tsx', 'DashboardPage');
  assert.deepEqual([...clinic.matchAll(/<div class="nil"><dd class="num">([^<]+)<\/dd>/g)].map(([, value]) => value), ['—', '—', '—', '—']);
  assert.ok(!clinic.includes('d-pcs'), 'no bar from figures not read');
});

test('without the sessions, nobody is said to be idle and no project is said to be quiet', () => {
  const projects = [project('p1', 'Shop', { blocked: null })];
  for (const overview of [answer({ projects, sessions: null }), answer({ projects, sessions: [], sessions_complete: false })]) {
    const h = harness({ overview });
    const rail = h.render('components/layout/DeskRail.tsx', 'DeskRail');
    assert.ok(rail.includes('>Shop<') && !rail.includes('没在跑') && !rail.includes('卡住'), rail);
    assert.ok(!h.render('pages/DashboardPage.tsx', 'DashboardPage').includes(h.desk.idle));
  }
  const idle = harness({ overview: answer({ projects, next: [{ id: 't', project_id: 'p1', title: 'Coupon rules' }] }) });
  const html = idle.render('pages/DashboardPage.tsx', 'DashboardPage');
  assert.ok(html.includes('<h2>没人在干活</h2>') && html.includes('Coupon rules'));
});

test('cut off from the service, the desk keeps what it showed and says since when', () => {
  const lost = { isError: true, error: new Error('Failed to fetch'), dataUpdatedAt: NOW - 5 * 60_000 };
  const h = harness({ overview: busyDesk(), overviewState: lost, search: '?project=p1' });
  const frame = h.render('components/layout/AppLayout.tsx', 'AppLayout');
  const clock = new Date(NOW - 5 * 60_000).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false });
  assert.match(frame, /^<div class="desk off"/);
  assert.ok(frame.includes(`<span>和后台断开了，画面停在 ${clock}</span><button type="button" class="d-btn">重试</button>`), frame);
  assert.ok(frame.includes('卡住 1') && frame.includes('>Session 0<'), 'the rail keeps its numbers and sessions');
  const page = h.render('pages/DashboardPage.tsx', 'DashboardPage');
  assert.deepEqual([...page.matchAll(/<dd class="num">([^<]+)<\/dd>/g)].map(([, value]) => value), ['0', '2', '1', '0']);

  const never = harness({ overview: undefined, overviewState: { isError: true, isPending: false, dataUpdatedAt: 0 } });
  assert.ok(never.render('components/layout/AppLayout.tsx', 'AppLayout').includes('<span>连不上后台</span>'));
});

test('an older service is not asked for the overview', () => {
  const h = harness({ overview: undefined, health: 7 });
  h.render('components/layout/DeskRail.tsx', 'DeskRail');
  const asked = h.queries.filter((query) => query.queryKey[0] === 'overview');
  assert.ok(asked.length > 0 && asked.every((query) => query.enabled === false));
});

test("a session's helpers are listed from what they are counted from, the rest of the finished a link to them alone", async () => {
  const { pageHarness, all, control, textOf } = await import('./page-harness.mjs');
  const finished = Array.from({ length: 6 }, (_, n) => ({ agent_id: `f${n}`, title: `Done ${n}`, harness: 'claude-code',
    state: n === 0 ? 'ended_unreported' : 'handed_back', started_at: iso(90), last_active_at: iso(n + 1), last_tool: null }));
  // At work: one the lanes' first page would not hold, behind a hundred finished ones.
  const crew = { agent_id: 'late', state: 'running', title: 'At work', harness: 'codex', last_tool: 'Edit',
    started_at: iso(9), last_active_at: iso(1) };
  const pane = (extra) => {
    const one = session('s1', 'p1', { subagents_running: 1, subagents_done: 108, subagents_working: [crew],
      subagents_finished: finished, ...extra });
    return pageHarness({
      entry: 'components/desk/SessionPane.tsx', exportName: 'SessionPane',
      props: { session: one, overview: answer({ projects: [project('p1', 'Shop')], sessions: [one] }), now: NOW },
    });
  };
  const h = pane();
  const desk = h.t.desk;
  assert.ok(textOf(all(h.render(), (node) => node.props.className === 'd-crew')[0]).includes('At work'));
  assert.ok(!h.queries.some((query) => query.queryKey[0] === 'execution'), 'no lanes are read for the pane');
  control(h.render(), desk.finished(108)).props.onClick();
  const tree = h.render();
  const titles = all(tree, (node) => node.props.className === 'd-done-row')
    .flatMap((row) => all(row, (node) => node.props.className === 'cut')).map(textOf);
  assert.deepEqual(titles, finished.map((item) => item.title));
  const [link] = all(tree, (node) => node.type === 'a' && textOf(node) === desk.allFinished(108));

  // The link's page itself: it asks for the whole session's finished ones, and says it shows only them.
  const [path, search] = (link.props.to ?? link.props.href).split('?');
  assert.equal(path, '/sessions/s1');
  const lanes = pageHarness({
    entry: 'pages/SessionLanesPage.tsx', exportName: 'SessionLanesPage', path, search, params: { sessionId: 's1' },
    mocks: { '@/components/execution/LaneDetailDrawer': { LaneDetailDrawer: () => null } },
  });
  const page = lanes.render();
  const asked = lanes.queries.find((query) => query.queryKey[0] === 'execution');
  await asked.queryFn({ pageParam: undefined });
  const request = new URL(lanes.calls.at(-1).path, 'http://x').searchParams;
  assert.deepEqual([request.get('session_id'), request.get('span'), request.get('finished_only')], ['s1', 'all', 'true']);
  assert.ok(textOf(page).includes(lanes.t.execution.onlyFinished));

  // As many listed as done: no link.
  const few = pane({ subagents_done: 2, subagents_finished: finished.slice(0, 2) });
  control(few.render(), few.t.desk.finished(2)).props.onClick();
  const short = few.render();
  assert.equal(all(short, (node) => node.props.className === 'd-done-row').length, 2);
  assert.equal(all(short, (node) => node.type === 'a' && textOf(node) === few.t.desk.allFinished(2)).length, 0);
});

test('the overview follows the machine chosen in the header: its sessions are asked for that node, the frame shares the answer', async () => {
  for (const [node, path] of [[null, '/api/overview'], ['studio-mac', '/api/overview?origin=studio-mac'], ['', '/api/overview?origin=']]) {
    const h = harness({ overview: answer(), node });
    h.render('pages/DashboardPage.tsx', 'DashboardPage');
    h.render('components/layout/DeskRail.tsx', 'DeskRail');
    const asked = h.queries.filter((query) => query.queryKey[0] === 'overview');
    assert.ok(asked.length >= 2 && asked.every((query) => query.queryKey[1] === node), String(node));
    await asked[0].queryFn({ signal: new AbortController().signal });
    assert.deepEqual(h.fetched, [path]);
  }
});
