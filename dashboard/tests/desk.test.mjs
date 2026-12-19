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
/** A date as the service lists a report's: the day only, `daysBack` before `from` on this computer's calendar. */
const dateOnly = (daysBack, from = new Date(NOW)) => {
  const day = new Date(from.getFullYear(), from.getMonth(), from.getDate() - daysBack);
  return [day.getFullYear(), day.getMonth() + 1, day.getDate()].map((n) => String(n).padStart(2, '0')).join('-');
};

/**
 * Render with every query answered from `answers` (by first key part), or failed with `failures`; `overview` is what
 * GET /api/overview said.
 */
function harness({ overview, overviewState = {}, path = '/', search = '', phone = false, answers = {}, failures = {}, health = 99, node = null, mocks: extra = {} } = {}) {
  const queries = [];
  const fetched = [];
  const navigations = [];
  let translations;
  const mocks = {
    'react-router-dom': {
      Link: ({ children, to, className, ...rest }) => React.createElement('a', { href: to, className, ...rest }, children),
      useLocation: () => ({ pathname: path, search }),
      useSearchParams: () => [new URLSearchParams(search), () => {}],
      useNavigate: () => (to) => navigations.push(to),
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
        const error = failures[query.queryKey[0]] ?? null;
        if (error) return { data: undefined, error, isError: true, isPending: false };
        const data = answers[query.queryKey[0]];
        return { data: data !== undefined && query.select ? query.select(data) : data, error, isError: false, isPending: false };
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
    '@/stores/nodeFilter': { useNodeFilter: (select) => select({ node, setNode() {} }) },
    '@/components/layout/GlobalSearch': { GlobalSearch: () => null },
    '@/components/sync/NodeFilter': { NodeFilter: () => null, CenterLink: () => null },
    '@/components/layout/NoticeBanner': { NoticeBanner: () => null },
    ...extra,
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
    navigations,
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

test('the navigation keeps five pages, puts the ten others behind "more", and settings at the bottom', () => {
  const h = harness({ overview: answer() });
  const { MAIN_NAV, MORE_NAV, SETTINGS_NAV } = h.load('components/layout/navigation.ts');
  assert.deepEqual(MAIN_NAV.map((item) => item.path), ['/', '/tasks', '/projects', '/reports', '/usage/overview']);
  assert.deepEqual(MAIN_NAV.map((item) => h.desk.nav[item.short]), ['总览', '任务', '项目', '报告', '用量']);
  assert.equal(MORE_NAV.length, 10);
  // Every address the old sidebar had is still an entry, once; analytics is on the activity page
  // (/events), the failures page is retired, and both old addresses lead on.
  const before = ['/', '/projects', '/tasks', '/events', '/meetings', '/agents', '/agent-live', '/reports',
    '/briefings', '/workflows', '/prompts', '/ecosystem', '/assets', '/usage/overview', '/usage/accounts', '/settings'];
  assert.deepEqual([...MAIN_NAV, ...MORE_NAV, SETTINGS_NAV].map((item) => item.path).sort(), before.sort());

  const closed = h.render('components/layout/DeskRail.tsx', 'DeskRail');
  const nav = closed.match(/<nav class="d-nav"[\s\S]*?<\/nav>/)[0];
  assert.equal([...nav.matchAll(/<a /g)].length, 5);
  assert.match(nav, /<button type="button" class="d-nav-i" aria-expanded="false"><span>更多<\/span><\/button>/);
  assert.match(closed, /<a href="\/settings" class="d-nav-i d-settings"><span>设置<\/span><\/a><\/aside>/);

  // Behind "more", on one of its pages: open by itself, that page marked.
  const inside = harness({ overview: answer(), path: '/events' }).render('components/layout/DeskRail.tsx', 'DeskRail');
  const more = inside.match(/<div class="d-more">[\s\S]*?<\/div><\/nav>/)[0];
  assert.equal([...more.matchAll(/<a /g)].length, 10);
  assert.match(more, /<a href="\/events" class="d-nav-i" aria-current="page"><span>活动<\/span><\/a>/);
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

test('the rail has one row a project: the ones at work first, saying what runs, each with its bar of four; the quiet ones folded', () => {
  const h = harness({ overview: busyDesk(), search: '?session=s4' });
  const rail = h.render('components/layout/DeskRail.tsx', 'DeskRail');
  // A project at work is one way in: its name, what runs in it, its bar; its sessions are on its pane.
  const rows = [...rail.matchAll(/<a href="\/\?project=(p\d)" class="d-run"[^>]*>([\s\S]*?)<\/a>/g)];
  assert.deepEqual(rows.map(([, id]) => id), ['p1', 'p2', 'p3']);
  assert.match(rows[0][2], /<strong class="cut" data-tip="">Shop<\/strong><small class="cut num" data-tip="">4 个会话在跑<\/small><\/span><span class="d-pcs mini" role="img" aria-label="近 7 天做完 0，正在做 2，暂缓 1，待办 0" title="近 7 天做完 0，正在做 2，暂缓 1，待办 0">/);
  assert.ok(!rail.includes('?session='), 'no row of its own for a session');
  assert.ok(!rail.includes('d-tag'), 'the rail tags no project');
  // An address naming a session marks the project it works in.
  assert.match(rail, /<a href="\/\?project=p2" class="d-run" aria-current="true">/);
  assert.match(rail, /class="d-runs dense"/, 'more than eight sessions: one line each');
  // The quiet project is folded, as there are more than eight sessions, with nothing beside it.
  assert.match(rail, /aria-expanded="false">1 个项目没在跑<\/button><\/div>/);
  // Outside the overview nothing is picked.
  const elsewhere = harness({ overview: busyDesk(), path: '/tasks', search: '?session=s4' });
  assert.ok(!elsewhere.render('components/layout/DeskRail.tsx', 'DeskRail').includes('aria-current="true"'));

  // One session at work: the row names it and what it does.
  const one = harness({ overview: answer({ projects: [project('p1', 'Shop'), project('p2', 'Clinic')],
    sessions: [session('s1', 'p1', { title: 'Checkout', subagents_running: 2 })] }) });
  const single = one.render('components/layout/DeskRail.tsx', 'DeskRail');
  assert.match(single, /<strong class="cut" data-tip="">Shop<\/strong><small class="cut num" data-tip="">Checkout · 2 个在做<\/small>/);
  // Few sessions: the quiet projects are open, one per line.
  assert.match(single, /<div class="d-quiet"><a href="\/\?project=p2" class="d-pname"><span class="cut" data-tip="">Clinic<\/span>/);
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

test("a date without a time is a day of this computer's calendar: today all day long, never hours ago", () => {
  const h = harness({ overview: answer() });
  const { ago } = h.load('components/desk/deskModel.ts');
  const en = h.load('i18n/en.ts').en.desk;
  const today = new Date(NOW);
  // From the first minute of the day to the last, 17:20 included (in Los Angeles already the next day in UTC).
  for (const [hour, minute] of [[0, 0], [7, 5], [17, 20], [23, 59]]) {
    const at = new Date(today.getFullYear(), today.getMonth(), today.getDate(), hour, minute);
    const said = (daysBack, desk = h.desk) => ago(dateOnly(daysBack, at), at.getTime(), desk);
    assert.deepEqual([said(0), said(1), said(3)], ['今天', '昨天', '3 天前'], `${hour}:${minute}`);
    assert.deepEqual([said(0, en), said(1, en), said(3, en)], ['today', 'yesterday', '3 d ago'], `${hour}:${minute}`);
  }
  // A day ahead of this calendar (a service in a later zone) is today, as an instant ahead is just now.
  assert.equal(ago(dateOnly(-1), NOW, h.desk), '今天');
  // Instants keep their hours and minutes.
  assert.equal(ago(iso(3 * 60), NOW, h.desk), '3 小时前');
});

test('the overview opens the picked project, a session\'s address its project, else the first at work; a phone picks nothing by itself', () => {
  const h = harness({ overview: answer() });
  const { picked } = h.load('components/desk/deskModel.ts');
  const desk = busyDesk();
  assert.deepEqual(picked(desk, { kind: 'session', id: 's4' }, false), { kind: 'project', id: 'p2' });
  assert.deepEqual(picked(desk, { kind: 'project', id: 'p4' }, false), { kind: 'project', id: 'p4' });
  assert.deepEqual(picked(desk, { kind: 'session', id: 'gone' }, false), { kind: 'project', id: 'p1' });
  assert.deepEqual(picked(desk, { kind: 'project', id: 'gone' }, false), { kind: 'project', id: 'p1' });
  assert.equal(picked(desk, null, true), null);
  assert.equal(picked(answer({ projects: [project('p1', 'Shop')] }), null, false), null);
});

test('a project picked lists its sessions at work, each on one row with its helpers on one line', () => {
  const helper = (id, extra = {}) => ({ agent_id: id, state: 'running', title: `Helper ${id}`,
    harness: 'claude-code', last_tool: 'Edit', started_at: iso(9), last_active_at: iso(2), ...extra });
  const overview = answer({ projects: [project('p1', 'Shop')],
    sessions: [session('s1', 'p1', { title: 'Checkout', subagents_running: 2, subagents_done: 1,
      subagents_working: [helper('l0'), helper('l1', { last_tool: 'Bash' })], subagents_finished: [helper('l2')] }),
    session('s2', 'p1', { title: 'Refunds', harness: 'codex', subagents_running: 0, last_tool: 'Read' })] });
  // A session's address (an older link) opens the same pane: its project's.
  for (const search of ['?project=p1', '?session=s1']) {
    const h = harness({ overview, search });
    const html = h.render('pages/DashboardPage.tsx', 'DashboardPage');
    assert.match(html, /<section class="d-pane"><header><div class="d-ttl"><h2>Shop<\/h2>/);
    const rows = [...html.matchAll(/<div class="d-cell d-sess">([\s\S]*?)<\/span><\/div>/g)].map(([, row]) => row);
    assert.equal(rows.length, 2);
    assert.match(rows[0], /<strong class="cut" data-tip="">Checkout<\/strong><small class="num">Claude Code · 2 个在做 · 30 分钟 · <a href="\/sessions\/s1\?span=all&amp;only=finished" class="to">已收工 1<\/a><\/small>/);
    assert.match(rows[0], /<small class="cut d-crewline" title="Helper l0 · 改文件 · 9 分钟\nHelper l1 · 跑命令 · 9 分钟">Helper l0 · Helper l1<\/small>/);
    assert.match(rows[1], /<strong class="cut" data-tip="">Refunds<\/strong><small class="num">Codex · 读代码 · 30 分钟<\/small>$/);
    // The helpers come with the overview: no lanes and no steps are asked for.
    assert.ok(!h.queries.some((query) => ['execution', 'activities'].includes(query.queryKey[0])));
  }
});

test('a name cut short in the rail or on the pane shows in full on hover: both hold the desk tip, the session names carry it', () => {
  // The tip itself (what is cut, where the card goes) is walked through in desk-followups.browser.py.
  const tip = { useCutTip: () => ({ handlers: { 'data-tips': '' }, card: React.createElement('i', { className: 'd-tip' }) }) };
  const overview = answer({ projects: [project('p1', 'Shop')], sessions: [session('s1', 'p1', { title: 'Checkout' })] });
  const h = harness({ overview, search: '?project=p1', mocks: { '@/components/desk/tip': tip } });
  const pane = h.render('pages/DashboardPage.tsx', 'DashboardPage');
  assert.match(pane, /<section class="d-pane" data-tips="">[\s\S]*<strong class="cut" data-tip="">Checkout<\/strong>[\s\S]*<i class="d-tip"><\/i><\/section>/);
  const rail = h.render('components/layout/DeskRail.tsx', 'DeskRail');
  assert.match(rail, /data-tips=""[\s\S]*<strong class="cut" data-tip="">Shop<\/strong><small class="cut num" data-tip="">Checkout[^<]*<\/small>/);
});

test('a project picked shows its four figures (a figure not read is a dash, not 0) and its own record', async () => {
  const overview = answer({
    projects: [project('p1', 'Shop', { completed_7d: 7, running: 2, blocked: 1, pending: 4 }),
      project('p2', 'Clinic', { completed_7d: null, running: null, blocked: null, pending: null })],
    blocked: [{ id: 't1', project_id: 'p1', title: 'Refund export', reason: 'which format', blocked_days: 3 }],
    next: [{ id: 't2', project_id: 'p1', title: 'Coupon rules' }],
  });
  const shop = harness({ overview, search: '?project=p1' }).render('pages/DashboardPage.tsx', 'DashboardPage');
  assert.deepEqual([...shop.matchAll(/<dd class="num">([^<]+)<\/dd>/g)].map(([, value]) => value), ['7', '2', '1', '4']);
  assert.match(shop, /<span class="d-pcs" role="img" aria-label="近 7 天做完 7，正在做 2，暂缓 1，待办 4">/);
  assert.match(shop, /<h3>暂缓<\/h3>/);
  assert.match(shop, /<strong class="cut">Refund export<\/strong><small class="cut">which format<\/small><\/span><span class="d-tag bad num">3 天<\/span>/);
  assert.match(shop, /<div class="d-next"><strong class="cut">Coupon rules<\/strong><\/div>/);
  assert.match(shop, /<a class="d-btn" href="\/projects\/p1">打开项目<\/a>|<a href="\/projects\/p1" class="d-btn">打开项目<\/a>/);

  // A project's own record: the week's pace, what moved last, its latest reports and runs, its usage.
  const digest = { created_7d: 3, closed_7d: 2, stale_running: 1, by_status: { failed: 0 },
    recent: [{ id: 't9', title: 'Coupon rules', activity_at: iso(14), activity_kind: 'memo', activity_memo_type: 'decision' }] };
  const record = harness({ overview, search: '?project=p1', answers: {
    'project-task-wall': { wall: {}, digest },
    reports: [{ id: 'r1', title: 'Q4 plan', topic: 'plan', date: dateOnly(0) }],
    workflows: [{ id: 'w1', wf_id: 'wf-1', name: 'refund-review', status: 'completed', updated_at: iso(14) }],
  } });
  const full = record.render('pages/DashboardPage.tsx', 'DashboardPage');
  assert.match(full, /<p class="d-meta num d-to-wall"><span><span>近 7 天新建 3<\/span><span>关闭 2<\/span><span>停滞 1<\/span><\/span><a href="\/tasks\?project=p1">任务看板<\/a><\/p>/);
  assert.match(full, /<a href="\/tasks\?project=p1&amp;task=t9" class="d-fi"><time class="num"[^>]*>14 分钟前<\/time><b>决策<\/b><span class="cut">Coupon rules<\/span><\/a>/);
  assert.match(full, /<a href="\/reports\?project=p1&amp;report=r1" class="d-fi"><span class="cut">Q4 plan<\/span><time class="num"[^>]*>今天<\/time><\/a>/);
  assert.match(full, /<a href="\/workflows\/wf-1" class="d-fi"><span class="cut">refund-review<\/span>/);
  // Each feed says its shape: when-how-what rows, or rows of a title and an end.
  assert.deepEqual([...full.matchAll(/<div class="(d-feed[^"]*)">/g)].map(([, name]) => name), ['d-feed', 'd-feed two', 'd-feed two']);
  assert.match(full, /<section class="d-pusage" aria-label="用量">[\s\S]*<a href="\/usage\/overview\?project=p1" class="to">全部<\/a>/);
  // The wall is read light: its digest, none of its to-do rows; the usage is the project's.
  const wall = record.queries.find((query) => query.queryKey[0] === 'project-task-wall');
  await wall.queryFn();
  assert.deepEqual(record.fetched, ['/api/projects/p1/task-wall?limit=0&fields=card']);
  assert.ok(record.queries.some((query) => query.queryKey.includes('p1') && query.queryKey.includes(365)), 'the year of this project');
  // Its runs are those of the machine chosen in the header, as on the runs' own page; its usage is every
  // machine's and every imported computer's together, as on the usage page.
  const onNode = harness({ overview, search: '?project=p1', node: 'studio-mac' });
  onNode.render('pages/DashboardPage.tsx', 'DashboardPage');
  assert.deepEqual(onNode.queries.find((query) => query.queryKey[0] === 'workflows').queryKey[1],
    { project_id: 'p1', limit: 5, origin: 'studio-mac' });
  await onNode.queries.find((query) => query.queryKey[1] === 'series').queryFn();
  const usageAsked = onNode.fetched.map((path) => new URL(path, 'http://os'));
  assert.deepEqual(usageAsked.map(({ pathname }) => pathname), ['/api/usage/series', '/api/pricing/usage-series']);
  assert.ok(usageAsked.every(({ searchParams }) => searchParams.get('project_id') === 'p1' && !searchParams.has('origin')));

  // A list not read is not an empty one: it says so under its title, with its way to the whole list.
  const down = harness({ overview, search: '?project=p1', failures: { reports: new Error('Failed to fetch') },
    answers: { workflows: [{ id: 'w1', wf_id: 'wf-1', name: 'refund-review', status: 'completed', updated_at: iso(14) }] } });
  const failed = down.render('pages/DashboardPage.tsx', 'DashboardPage');
  assert.match(failed, /<h3 class="d-phead">最近报告<a href="\/reports\?project=p1" class="to">全部<\/a><\/h3><p role="alert"[^>]*>加载失败: Failed to fetch<\/p>/);
  assert.match(failed, /<a href="\/workflows\/wf-1" class="d-fi">/, 'the runs read are shown beside it');
  const nothing = harness({ overview, search: '?project=p1', answers: { reports: [], workflows: [] } }).render('pages/DashboardPage.tsx', 'DashboardPage');
  assert.ok(!nothing.includes('最近报告') && !nothing.includes('role="alert"'), 'none read and none there: no block');

  const clinic = harness({ overview, search: '?project=p2' }).render('pages/DashboardPage.tsx', 'DashboardPage');
  assert.deepEqual([...clinic.matchAll(/<button type="button" class="d-fig nil"[^>]*><dd class="num">([^<]+)<\/dd>/g)].map(([, value]) => value), ['—', '—', '—', '—']);
  assert.ok(!clinic.includes('d-pcs'), 'no bar from figures not read');
});

test('without the sessions, nobody is said to be idle and no project is said to be quiet', () => {
  const projects = [project('p1', 'Shop', { blocked: null })];
  for (const overview of [answer({ projects, sessions: null }), answer({ projects, sessions: [], sessions_complete: false })]) {
    const h = harness({ overview });
    const rail = h.render('components/layout/DeskRail.tsx', 'DeskRail');
    assert.ok(rail.includes('>Shop<') && !rail.includes('没在跑') && !rail.includes('d-tag'), rail);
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
  assert.ok(frame.includes('正在做 2，暂缓 1') && frame.includes('4 个会话在跑'), 'the rail keeps its numbers and sessions');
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

test("a session's helpers are listed from what they are counted from, its finished ones a link to them alone", async () => {
  const { pageHarness, all, textOf } = await import('./page-harness.mjs');
  // At work: one the lanes' first page would not hold, behind a hundred finished ones.
  const crew = { agent_id: 'late', state: 'running', title: 'At work', harness: 'codex', last_tool: 'Edit',
    started_at: iso(9), last_active_at: iso(1) };
  const row = (extra) => pageHarness({
    entry: 'components/desk/SessionRow.tsx', exportName: 'SessionRow',
    props: { session: session('s1', 'p1', { subagents_running: 1, subagents_done: 108, subagents_working: [crew], ...extra }), now: NOW },
  });
  const h = row();
  const tree = h.render();
  assert.equal(textOf(all(tree, (node) => node.props.className === 'cut d-crewline')[0]), 'At work');
  assert.ok(!h.queries.some((query) => query.queryKey[0] === 'execution'), 'no lanes are read for the row');
  const [link] = all(tree, (node) => node.type === 'a' && textOf(node) === h.t.desk.finished(108));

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

  // None finished, none at work: no link, no line of helpers.
  const quiet = row({ subagents_running: 0, subagents_done: 0, subagents_working: [] }).render();
  assert.equal(all(quiet, (node) => node.type === 'a').length, 0);
  assert.equal(all(quiet, (node) => node.props.className === 'cut d-crewline').length, 0);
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

test("the pane's usage, failed while the service was away, is read again once the desk is back in touch", async () => {
  const { pageHarness } = await import('./page-harness.mjs');
  const service = { away: true };
  const pane = (usage) => {
    let reads = 0;
    const h = pageHarness({
      entry: 'components/desk/PaneUsage.tsx', exportName: 'PaneUsage', props: { projectId: 'p1' },
      answer: (key) => {
        if (key[0] === 'health') return { data: { contract: { current: 99 } } };
        // The desk is cut off while the overview's last request failed; it keeps what it showed.
        if (key[0] === 'overview') return { data: answer(), ...(service.away && { error: new Error('Failed to fetch') }) };
        if (key[1] === 'series') return { ...usage, refetch: async () => { reads += 1; } };
        return {};
      },
    });
    const step = () => { const html = h.html(); h.runEffects(); return html; };
    return { step, reads: () => reads };
  };

  // Given a project opened while the service was away: its usage failed
  service.away = true;
  const failed = pane({ data: undefined, error: new Error('Failed to fetch') });
  assert.match(failed.step(), /<p role="alert"[^>]*>加载失败: Failed to fetch<\/p>/);
  failed.step();
  assert.equal(failed.reads(), 0, 'nothing is asked again while the service is away');
  // When the desk is back in touch, then the usage is read again, once, without leaving the project
  service.away = false;
  failed.step();
  failed.step();
  assert.equal(failed.reads(), 1);

  // A usage read that did not fail is left as read on opening, as on the usage page.
  service.away = true;
  const read = pane({ data: undefined, error: null });
  read.step();
  service.away = false;
  read.step();
  assert.equal(read.reads(), 0);
});
