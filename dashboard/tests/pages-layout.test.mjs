// The task wall, the project list and a project's page, as the user meets them: what the first
// screen answers, that every number and action the pages had is still on them (folded or moved,
// never dropped), and that every write ends visibly, in success and in refusal.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { all, control, event, levelTags, pageHarness, textOf } from './page-harness.mjs';

const at = (daysAgo) => new Date(Date.now() - daysAgo * 86_400_000).toISOString();
const project = { id: 'p1', name: 'Alpha', root_path: '/alpha', description: 'Alpha does one thing',
  created_at: '2026-12-01T10:00:00Z', updated_at: at(1) };
const other = { id: 'p2', name: 'Beta', root_path: '/beta', description: '', created_at: '2026-11-01T10:00:00Z', updated_at: at(9) };
const health = { data: { status: 'ok', contract: { current: 99 } } };

function task(id, extra = {}) {
  return { id, team_id: 't1', title: `Task ${id}`, description: '', status: 'pending', result: null, priority: 'medium',
    horizon: 'short', tags: [], created_at: at(3), started_at: null, completed_at: null, project_id: 'p1', revision: 1,
    wall_days: 3, idle_days: 0, stale: false, blocked_days: null, ...extra };
}
function item(id, extra = {}) {
  return { id, title: `Task ${id}`, status: 'pending', priority: 'medium', horizon: 'short', created_at: at(3),
    activity_at: at(0.1), activity_kind: 'created', activity_memo_type: '', activity_by: 'builder',
    idle_days: 0, wall_days: 3, stale: false, blocked_days: null, ...extra };
}

const digest = {
  project_id: 'p1', as_of: at(0), open_total: 14,
  by_status: { pending: 9, running: 3, blocked: 1, failed: 1 }, by_horizon: { short: 9, mid: 4, long: 1 },
  matrix: {}, by_priority: { high: 2 }, created_7d: 6, closed_7d: 4, completed_total: 40,
  stale_days: 7, stale_running: 1, dormant_days: 30, dormant_pending: 2, blocked_oldest_days: 12.4,
  recent: [item('moved', { activity_kind: 'progress', status: 'running' })],
  top: [item('first', { priority: 'high', wall_days: 20 })],
  heads: {},
  stuck: [item('held', { status: 'blocked', blocked_days: 12.4 }), item('quiet', { status: 'running', stale: true, idle_days: 9 })],
  waiting_user: [item('ask', { status: 'running', parent_title: 'Parent work' })],
  text: '',
};
const wall = {
  wall: {
    short: [task('first', { priority: 'high' }), task('doing', { status: 'running', last_activity_at: at(0.2) }),
      task('quiet', { status: 'running', stale: true, idle_days: 9 }), task('held', { status: 'blocked', blocked_days: 12.4 })],
    mid: [task('mid-1', { horizon: 'mid' })],
    long: [task('long-1', { horizon: 'long' })],
  },
  stats: { total: 14, by_priority: {}, by_status: {}, avg_score: 0 },
  digest, not_shown: { pending: 3 },
};

function wallPage({ search = '', api } = {}) {
  return pageHarness({
    entry: 'pages/TasksPage.tsx', exportName: 'TasksPage', search, path: '/tasks',
    answer: ([key, id]) => {
      if (key === 'health') return health;
      if (key === 'projects') return { data: { data: [project, other], total: 2 } };
      if (key === 'project-task-wall') return { data: id === 'p1' ? wall : { ...wall, digest: { ...digest, project_id: id } } };
      if (key === 'tasks' && id) return { data: { data: task(id, { description: `About ${id}` }) } };
      return {};
    },
    api,
  });
}

/* ---------- the task wall ---------- */

test('the wall opens on where the project stands, with every number the old strip carried', () => {
  const h = wallPage();
  const html = h.html();
  const t = h.t;
  // The four figures of the overview, the same words.
  for (const [label, value] of [[t.desk.figures.done, 4], [t.desk.figures.doing, 3], [t.desk.figures.stuck, 1], [t.desk.figures.todo, 9]]) {
    assert.match(html, new RegExp(`${value}</dd>|>${value}<`), label);
    assert.ok(html.includes(label), label);
  }
  // The numbers that need a look, one line.
  for (const line of [t.tasks.metaOpen(14), t.tasks.metaStale(1), t.tasks.metaFailed(1), t.tasks.metaBlockedOldest(12),
    t.tasks.metaDormant(2, 30), t.tasks.metaCreated(6)]) assert.ok(html.includes(line), line);
  // Open tasks by horizon are the columns' own counts.
  for (const [title, count] of [[t.tasks.horizonShort, 4], [t.tasks.horizonMid, 1], [t.tasks.horizonLong, 1]]) {
    assert.ok(html.includes(`${title}<i class="num">${count}</i>`), title);
  }
  // What moved, what is stuck (what waits on the user first, tagged), what comes next.
  const tree = h.render();
  const list = (title) => all(tree, (node) => node.props['aria-label'] === title)[0];
  assert.ok(textOf(list(t.tasks.overviewRecent)).includes('Task moved'));
  const stuck = textOf(list(t.tasks.overviewStuck));
  assert.ok(stuck.indexOf('Task ask') < stuck.indexOf('Task held') && stuck.includes(t.taskManage.waitingUser));
  assert.ok(stuck.includes('Parent work'), 'a waiting subtask names its parent');
  assert.ok(textOf(list(t.desk.next)).includes('Task first'));
  // The rows the page did not load, and the finished ones, folded.
  assert.ok(html.includes(t.tasks.pendingNotLoaded(3)));
  assert.ok(html.includes(t.tasks.completedHeader(40, 4)));
  // One title (the frame's), no sentence explaining how the numbers are counted.
  assert.ok(!html.includes('项目任务墙') && !html.includes('统计包含子任务'));
});

test('a figure filters the columns, and the address keeps the project, the filter and the open task', () => {
  const h = wallPage();
  control(h.render(), `1${h.t.desk.figures.stuck}`, { exact: false }).props.onClick();
  assert.equal(h.search().get('only'), 'blocked');
  const filtered = wallPage({ search: 'project=p1&only=blocked&task=held' });
  const tree = filtered.render();
  const columns = all(tree, (node) => node.props.className === 'd-col').map(textOf).join('');
  assert.ok(columns.includes('Task held') && !columns.includes('Task first') && !columns.includes('Task doing'));
  // The filter says so and clears in one click; the task opened from the address is open.
  assert.ok(textOf(control(tree, filtered.t.tasks.clearFilter)).includes(filtered.t.desk.figures.stuck));
  const dialog = all(tree, (node) => node.props.role === 'dialog')[0];
  assert.ok(dialog && textOf(dialog).includes('About held'));
  control(tree, filtered.t.tasks.clearFilter).props.onClick();
  assert.equal(filtered.search().get('only'), null);
  assert.equal(filtered.search().get('task'), 'held');
  // An address of another project opens it; a project that is gone falls back to the first.
  const second = wallPage({ search: 'project=p2' });
  second.render();
  assert.ok(second.queries.some((query) => query.queryKey[0] === 'project-task-wall' && query.queryKey[1] === 'p2'));
  const gone = wallPage({ search: 'project=removed' });
  gone.render();
  assert.ok(gone.queries.some((query) => query.queryKey[0] === 'project-task-wall' && query.queryKey[1] === 'p1'));
});

test('the finished figure opens the finished tasks, from the wall and from a project, and the address keeps it', () => {
  const finishedOpen = (h) => all(h.render(), (node) => node.props.id === 'done')
    .flatMap((section) => all(section, (node) => node.props['aria-expanded'] !== undefined))[0]?.props['aria-expanded'];
  const asked = (h) => h.queries.some((query) => String(query.queryKey).includes('completed') && query.enabled !== false);
  // Arriving from a project's 7-day figure: open, and read.
  const arrived = wallPage({ search: 'project=p1&show=done' });
  assert.equal(finishedOpen(arrived), true);
  assert.ok(asked(arrived), 'the finished tasks are asked for');
  // On the wall itself: the figure opens them and says so in the address; folding them takes it out.
  const h = wallPage({ search: 'project=p1' });
  assert.equal(finishedOpen(h), false);
  control(h.render(), `4${h.t.desk.figures.done}`, { exact: false }).props.onClick();
  assert.equal(h.search().get('show'), 'done');
  const opened = wallPage({ search: h.search().toString() });
  assert.equal(finishedOpen(opened), true);
  all(opened.render(), (node) => node.props.id === 'done')
    .flatMap((section) => all(section, (node) => node.props['aria-expanded'] !== undefined))[0].props.onClick();
  assert.equal(opened.search().get('show'), null);
});

test('stuck is blocked only, as its figure counts: a failed task is in the whole wall, never under stuck', () => {
  const failing = { ...wall, wall: { ...wall.wall, short: [...wall.wall.short, task('broke', { status: 'failed' })] } };
  const page = (search) => pageHarness({
    entry: 'pages/TasksPage.tsx', exportName: 'TasksPage', search, path: '/tasks',
    answer: ([key]) => (key === 'health' ? health : key === 'projects' ? { data: { data: [project, other], total: 2 } }
      : key === 'project-task-wall' ? { data: failing } : {}),
  });
  const sections = (h) => Object.fromEntries(all(h.render(), (node) => node.props.className === 'd-sec')
    .map((node) => [node.props['aria-label'], textOf(node)]));
  const filtered = page('project=p1&only=blocked');
  const t = filtered.t.tasks;
  const stuck = sections(filtered);
  assert.deepEqual(Object.keys(stuck), [t.sectionBlocked]);
  assert.ok(stuck[t.sectionBlocked].includes('Task held') && !stuck[t.sectionBlocked].includes('Task broke'));
  assert.ok(stuck[t.sectionBlocked].startsWith(`${t.sectionBlocked}1`), 'counted as its figure counts');
  const whole = sections(page('project=p1'));
  assert.ok(!whole[t.sectionBlocked].includes('Task broke'));
  assert.ok(whole[t.sectionFailed]?.includes('Task broke'), 'the failed task is still on the wall');
});

test('marking a task complete says so; a refusal stays in the dialog with the reason', async () => {
  for (const refuse of [false, true]) {
    const h = wallPage({ search: 'project=p1&task=first', api: async (path) => {
      if (path.endsWith('/complete') && refuse) throw new Error('the service refused');
      return { data: task('first', { status: 'completed' }), message: 'Task completed' };
    } });
    control(h.render(), h.t.taskManage.complete).props.onClick();
    await h.settle();
    const html = h.html();
    assert.ok(h.calls.some((call) => call.path === '/api/tasks/first/complete' && call.method !== 'GET'));
    if (refuse) {
      assert.match(html, /role="alert"[^>]*>(?:(?!<\/div>).)*the service refused/s);
      assert.ok(!html.includes('Task completed'));
    } else {
      assert.match(html, /role="status"[^>]*>Task completed</);
    }
  }
});

test("a write's result is told in a live region that is on the page before it is told, outside any dialog", async () => {
  // A modal dialog leaves out of what it makes inert only the live regions there when it opens: the
  // region must be there, empty, before anything is told, and never inside the dialog itself.
  const region = /<div role="status" aria-live="polite" class="d-toast[^"]*">([^<]*)<\/div>/;
  const h = wallPage({ search: 'project=p1&task=first', api: async () => ({ data: task('first', { status: 'completed' }), message: 'Task completed' }) });
  const before = h.html();
  assert.equal(before.match(region)?.[1], '');
  assert.ok(before.indexOf('role="dialog"') > -1 && before.indexOf('aria-live="polite"') < before.indexOf('role="dialog"'));
  control(h.render(), h.t.taskManage.complete).props.onClick();
  await h.settle();
  const after = h.html();
  assert.equal(after.match(region)?.[1], 'Task completed');
  assert.ok(after.includes('role="dialog"'), 'told while the task stays open');
  assert.equal(after.match(/aria-live="polite"/g).length, 1, 'one region per page');
});

test('creating a task says so; a refusal stays in the dialog with the reason', async () => {
  for (const refuse of [false, true]) {
    const h = wallPage({ search: 'project=p1', api: async (path, options) => {
      if (options?.method === 'POST' && refuse) throw new Error('no such team');
      return { data: task('made', { title: 'Made here' }), message: '' };
    } });
    control(h.render(), h.t.tasks.createTask).props.onClick();
    const title = all(h.render(), (node) => node.type === 'input' && node.props.id === 'task-title')[0];
    title.props.onChange(event('Made here'));
    control(all(h.render(), (node) => node.props.role === 'dialog')[0], h.t.tasks.submit).props.onClick();
    await h.settle();
    const html = h.html();
    assert.ok(h.calls.some((call) => call.method === 'POST'), 'the task is sent');
    if (refuse) {
      assert.ok(html.includes('role="dialog"') && html.includes(h.t.common.submitFailed('no such team')));
    } else {
      assert.ok(!html.includes('role="dialog"'), 'the dialog closes');
      assert.match(html, new RegExp(`role="status"[^>]*>${h.t.common.saved}<`));
    }
  }
});

test('a priority reads by its shape, the same wherever it shows: a solid danger tag, or three, two or one lit bars', () => {
  // Given a task of each priority on the wall, under next, in the finished list, and the critical one open
  const levels = ['critical', 'high', 'medium', 'low'];
  const rows = levels.map((priority) => ({ id: `done-${priority}`, title: `Done ${priority}`, priority, completed_at: at(1),
    created_at: at(2), parent_id: null }));
  for (const lang of ['zh', 'en']) {
    const h = pageHarness({
      entry: 'pages/TasksPage.tsx', exportName: 'TasksPage', search: 'project=p1&show=done&task=critical', path: '/tasks', lang,
      answer: ([key, id]) => {
        if (key === 'health') return health;
        if (key === 'projects') return { data: { data: [project], total: 1 } };
        if (key === 'project-task-wall') return { data: { ...wall, digest: { ...digest, top: levels.map((priority) => item(priority, { priority })) },
          wall: { short: levels.map((priority) => task(priority, { priority })), mid: [], long: [] } } };
        if (key === 'project-task-completed') return { data: { pages: [{ completed: rows, completed_has_more: false }] } };
        if (key === 'tasks' && id) return { data: { data: task(id, { priority: id }) } };
        return {};
      },
    });
    const t = h.t.taskCard;
    // When the page shows, Then each priority shows as its own shape: on the card, under next, in the finished list, in the detail
    const words = { critical: t.priorityCritical, high: t.priorityHigh, medium: t.priorityMedium, low: t.priorityLow };
    const shape = (priority) => (priority === 'critical'
      ? { text: `!${words.critical}`, critical: true, bars: 0, lit: 0 }
      : { text: words[priority], critical: false, bars: 3, lit: { high: 3, medium: 2, low: 1 }[priority] });
    const expected = [...levels, ...levels, ...levels, 'critical'].map(shape);
    const shown = levelTags(h.render());
    assert.equal(shown.length, expected.length, `${lang}: cards, next, finished and the detail`);
    assert.deepEqual([...shown].sort((a, b) => a.text.localeCompare(b.text)), [...expected].sort((a, b) => a.text.localeCompare(b.text)), lang);
  }
  // And the project list's top tasks show the same
  const list = listPage();
  control(all(list.render(), (node) => node.type === 'article')[0], list.t.projects.more(1), { exact: false }).props.onClick();
  assert.deepEqual(levelTags(list.render()), [{ text: list.t.taskCard.priorityHigh, critical: false, bars: 3, lit: 3 }]);
  // And the colours are the levels': high its own warm colour, medium amber, low grey, the unlit bars faint in the same colour
  const desk = readFileSync(new URL('../src/components/desk/desk.css', import.meta.url), 'utf8');
  for (const [level, colour] of [['high', '--level-high'], ['medium', '--warning'], ['low', '--muted-foreground']]) {
    assert.match(desk, new RegExp(`\\.d-level\\.${level} \\{ --level: var\\(${colour}\\); \\}`), level);
  }
  assert.match(desk, /\.d-level rect \{ fill: var\(--level\); opacity: \.22; \}/);
  assert.match(desk, /\.d-level rect\.on \{ opacity: 1; \}/);
  assert.match(desk, /\.d-level\.critical \{[^}]*background: var\(--destructive\); color: var\(--destructive-foreground\);/);
});

/* ---------- the project list ---------- */

const overview = { as_of: at(0), sessions_complete: true, blocked: [], next: [], done: [],
  projects: [{ project_id: 'p1', completed_7d: 4, running: 3, blocked: 1, pending: 9 },
    { project_id: 'p2', completed_7d: 0, running: 0, blocked: 0, pending: 2 }],
  sessions: [{ project_id: 'p1', session_id: 's1', harness: 'codex' }] };
const briefs = { data: [
  { project_id: 'p1', status: 'active', active_teams: 2, pending_tasks: 9, running_tasks: 3, open_tasks: 14,
    completed_tasks: 40, last_activity_at: at(0.01), top_tasks: [{ id: 'first', title: 'Ship the thing', priority: 'high' }] },
  { project_id: 'p2', status: 'inactive', active_teams: 0, pending_tasks: 2, running_tasks: 0, open_tasks: 2,
    completed_tasks: 0, last_activity_at: null, top_tasks: [] },
], total: 2 };

function listPage({ api } = {}) {
  return pageHarness({
    entry: 'pages/ProjectsPage.tsx', exportName: 'ProjectsPage', path: '/projects',
    answer: ([key, sub]) => {
      if (key === 'health') return health;
      if (key === 'overview') return { data: overview };
      if (key === 'projects' && sub === 'briefs') return { data: briefs };
      if (key === 'projects') return { data: { data: [other, project], total: 2 } };
      return {};
    },
    api,
  });
}

test('each project card says how it stands and who is at work, and keeps the list rows and their fold', () => {
  const h = listPage();
  const t = h.t;
  const tree = h.render();
  const cards = all(tree, (node) => node.type === 'article');
  assert.deepEqual(cards.map((card) => card.props['aria-label']), ['Alpha', 'Beta'], 'the one at work first');
  const alpha = cards[0];
  const text = textOf(alpha);
  assert.ok(all(alpha, (node) => node.type === 'a' && node.props.href === '/projects/p1').length === 1, 'the name opens it');
  for (const shown of ['Alpha does one thing', t.projects.statusActive, t.projects.sessionsRunning(1), t.projects.lastActive,
    t.projects.createdOn('2026/12/1'), t.desk.figures.done, t.desk.figures.stuck]) {
    assert.ok(text.includes(shown), shown);
  }
  const figures = all(alpha, (node) => node.type === 'dd').map(textOf);
  assert.deepEqual(figures, ['4', '3', '1', '9'], 'the overview\'s four figures for this project');
  // The old expanded row: active teams, pending tasks and the top tasks, one click away; a top task opens on the wall.
  control(alpha, t.projects.more(1), { exact: false }).props.onClick();
  const opened = textOf(all(h.render(), (node) => node.type === 'article')[0]);
  for (const shown of [t.projects.expandActiveTeams(2), t.projects.expandPendingTasks(9), 'Ship the thing']) {
    assert.ok(opened.includes(shown), shown);
  }
  assert.ok(h.html().includes('href="/tasks?project=p1&amp;task=first"'));
  assert.ok(textOf(all(h.render(), (node) => node.type === 'article')[1]).includes(t.projects.statusInactive));
  // Start a new one and delete one, from the same page.
  control(tree, t.projects.createProject);
  control(tree, t.projects.deleteNamed('Beta'));
});

test('deleting a project asks first: it says what goes and what stays, starts on cancel, and cancel deletes nothing', async () => {
  const h = listPage({ api: async () => ({ data: null }) });
  const t = h.t;
  control(h.render(), t.projects.deleteNamed('Alpha')).props.onClick();
  const dialog = all(h.render(), (node) => node.props.role === 'dialog')[0];
  const text = textOf(dialog);
  assert.ok(text.includes(t.projects.confirmDeleteTitle('Alpha')) && text.includes(t.projects.deleteLoses) && text.includes(t.projects.deleteScope));
  const cancel = control(dialog, t.common.cancel);
  const focus = all(dialog, (node) => node.props['data-initial-focus'])[0];
  assert.ok(focus && focus.props.ref && focus.props.ref === cancel.props.ref, 'the focus starts on cancel');
  cancel.props.onClick();
  await h.settle();
  assert.ok(!h.html().includes('role="dialog"'));
  assert.deepEqual(h.calls, []);
});

test('a confirmed delete says so; a refused one keeps the dialog with the reason', async () => {
  for (const refuse of [false, true]) {
    const h = listPage({ api: async () => { if (refuse) throw new Error('still in use'); return { data: null }; } });
    const t = h.t;
    control(h.render(), t.projects.deleteNamed('Alpha')).props.onClick();
    control(all(h.render(), (node) => node.props.role === 'dialog')[0], t.projects.confirmDelete).props.onClick();
    await h.settle();
    assert.deepEqual(h.calls.map((call) => `${call.method} ${call.path}`), ['DELETE /api/projects/p1']);
    const html = h.html();
    if (refuse) {
      assert.ok(html.includes('role="dialog"') && html.includes(t.common.submitFailed('still in use')));
    } else {
      assert.ok(!html.includes('role="dialog"'));
      assert.match(html, new RegExp(`role="status"[^>]*>${t.projects.deleted('Alpha')}<`));
    }
  }
});

test('creating a project says so; a refusal stays in the dialog with the reason', async () => {
  for (const refuse of [false, true]) {
    const h = listPage({ api: async () => { if (refuse) throw new Error('name taken'); return { data: { id: 'p3' } }; } });
    const t = h.t;
    control(h.render(), t.projects.createProject).props.onClick();
    all(h.render(), (node) => node.props.id === 'project-name')[0].props.onChange(event('Gamma'));
    all(h.render(), (node) => node.type === 'form')[0].props.onSubmit(event());
    await h.settle();
    const html = h.html();
    if (refuse) assert.ok(html.includes('role="dialog"') && html.includes(t.common.submitFailed('name taken')));
    else assert.match(html, new RegExp(`role="status"[^>]*>${t.projects.created('Gamma')}<`));
  }
});

/* ---------- a team on a project's page ---------- */

const team = { id: 't1', name: 'session-0b0b0b0b', project_id: 'p1', status: 'active',
  config: { kind: 'session', owner_session_id: '0b0b0b0b-0000' }, created_at: at(2) };
const member = { id: 'a1', team_id: 't1', name: 'builder-1', role: 'builder', status: 'busy', last_active_at: at(0.01), created_at: at(1) };

function teamCard({ api, props = {} } = {}) {
  return pageHarness({
    entry: 'components/projects/ActiveTeamCard.tsx', exportName: 'ActiveTeamCard', path: '/projects/p1',
    props: { team, sessions: [], ...props },
    answer: ([key, , projectId]) => {
      if (key === 'health') return health;
      if (key === 'team-live-agents' || String(key).includes('live')) {
        return { data: { data: [{ id: 't1', name: team.name, agent_count: 2, leader_count: 1, agents: [member] }] } };
      }
      if (key === 'team-activities') return { data: { data: [], total: 0 } };
      if (key === 'decisions') return { data: { data: [] } };
      return projectId === undefined ? {} : {};
    },
    api,
  });
}

test('a member card has no delete, and the activity and decisions are asked for only once opened', () => {
  const h = teamCard();
  const t = h.t;
  const tree = h.render();
  const html = h.html();
  assert.ok(html.includes('builder-1'));
  for (const gone of ['删除成员', '删除 Agent', 'Delete member']) assert.ok(!html.includes(gone), gone);
  assert.equal(all(tree, (node) => /delete|删除/i.test(`${node.props['aria-label'] ?? ''}${node.props.title ?? ''}`)).length, 0);
  const asked = (key) => h.queries.filter((query) => query.queryKey[0] === key && query.enabled !== false);
  assert.equal(asked('team-activities').length, 0);
  assert.equal(asked('decisions').length, 0);
  control(tree, t.projectDetail.activityTracking).props.onClick();
  h.render();
  assert.deepEqual(asked('team-activities').map((query) => query.queryKey), [['team-activities', 't1']]);
  control(h.render(), t.projectDetail.decisionTimeline).props.onClick();
  h.render();
  assert.equal(asked('decisions').length > 0, true);
});

test('starting a meeting or a task from a team ends visibly, in success and in refusal', async () => {
  for (const refuse of [false, true]) {
    const h = teamCard({ api: async () => { if (refuse) throw new Error('team is closed'); return { data: { id: 'm1' }, message: '' }; } });
    const t = h.t;
    // A task.
    control(h.render(), t.projectDetail.runTask).props.onClick();
    const inputs = () => all(h.render(), (node) => node.type === 'input');
    inputs()[0].props.onChange(event('Look again'));
    all(h.render(), (node) => node.type === 'form')[0].props.onSubmit(event());
    await h.settle();
    let html = h.html();
    if (refuse) assert.ok(html.includes('role="dialog"') && html.includes(t.common.submitFailed('team is closed')));
    else assert.match(html, new RegExp(`role="status"[^>]*>${t.common.saved}<`));
    // A meeting.
    const m = teamCard({ api: async () => { if (refuse) throw new Error('team is closed'); return { data: { id: 'm1' } }; } });
    control(m.render(), t.projectDetail.startMeeting).props.onClick();
    all(m.render(), (node) => node.type === 'input')[0].props.onChange(event('Why so slow'));
    all(m.render(), (node) => node.type === 'form')[0].props.onSubmit(event());
    await m.settle();
    html = m.html();
    if (refuse) assert.ok(html.includes('role="dialog"') && html.includes(t.common.submitFailed('team is closed')));
    else assert.deepEqual(m.navigations, ['/meetings/m1']);
  }
});

/* ---------- a project's page ---------- */

function projectPage({ search = '', lang = 'zh' } = {}) {
  const stub = (name) => ({ [name]: () => null });
  return pageHarness({
    entry: 'pages/ProjectDetailPage.tsx', exportName: 'ProjectDetailPage', path: '/projects/p1', params: { projectId: 'p1' }, search, lang,
    answer: ([key, id, part]) => {
      if (key === 'health') return health;
      if (key === 'overview') return { data: overview };
      if (key === 'projects' && id === 'p1' && part === 'summary') return { data: { sessions: [], session_count: 0, sessions_complete: true, unattributed_running_tasks: 0, leaders: [] } };
      if (key === 'projects' && id === 'p1' && part === 'session-runs') return { data: { total: 7, items: [], next_cursor: null, complete: true } };
      if (key === 'projects' && id === 'p1') return { data: { data: project } };
      if (key === 'teams') return { data: { data: [], total: 0 } };
      return {};
    },
    mocks: {
      '@/components/usage-overview/UsageOverview': stub('UsageOverview'),
      '@/components/ecosystem/EcosystemSettingsPanel': stub('EcosystemSettingsPanel'),
      '@/components/session-launch/SessionLaunchButton': stub('SessionLaunchButton'),
    },
  });
}

test("a project's page opens on how its tasks stand, and a figure opens that slice of the wall", () => {
  const h = projectPage();
  const t = h.t;
  const tree = h.render();
  const html = h.html();
  assert.ok(html.includes('<h2>Alpha</h2>') && html.includes('Alpha does one thing'));
  assert.ok(html.includes('href="/projects"'), 'back to the list');
  assert.deepEqual(all(tree, (node) => node.type === 'dd').slice(0, 4).map(textOf), ['4', '3', '1', '9']);
  for (const line of [`${t.projectDetail.historyTeams} 7`, `${t.projectDetail.sessionsCount} 0`, t.projectDetail.createdOn('2026/12/1')]) {
    assert.ok(html.includes(line), line);
  }
  control(tree, `1${t.desk.figures.stuck}`, { exact: false }).props.onClick();
  control(tree, `4${t.desk.figures.done}`, { exact: false }).props.onClick();
  assert.deepEqual(h.navigations, ['/tasks?project=p1&only=blocked', '/tasks?project=p1&show=done']);
});

test("tasks waiting on the user line up whatever their projects are called, and one project's need no names", () => {
  const waits = (id, project_id) => ({ ...item(id), project_id, waiting_on: { kind: 'user', target_id: '', reason: `why ${id}` } });
  const h = pageHarness({ entry: 'components/tasks/WaitingUserTasks.tsx', exportName: 'WaitingUserTasks', path: '/', lang: 'zh',
    answer: ([key, name]) => {
      if (key === 'projects') return { data: { data: [project, other] } };
      if (key === 'task-wall' && name === 'waiting-user') return { data: { data: [waits('a', 'p1'), waits('b', 'p2')] } };
      return {};
    } });
  // Given tasks of two projects waiting, When the page lists every project's, Then the rows share their columns, each led by its project
  const [rows] = all(h.render(), (node) => /^d-rows/.test(node.props?.className ?? ''));
  assert.equal(rows.props.className, 'd-rows led');
  assert.deepEqual(all(rows, (node) => node.props?.className === 'lead').map(textOf), ['Alpha', 'Beta']);
});

/** The overview with Beta picked; `pace`: the digest of Beta's wall, or none read (yet). */
function deskPage({ lang = 'zh', pace } = {}) {
  const desk = { ...overview, projects: [{ ...overview.projects[0], name: 'Alpha' },
    { ...overview.projects[1], name: 'Beta', running: 2 }] };
  return pageHarness({ entry: 'pages/DashboardPage.tsx', exportName: 'DashboardPage', search: 'project=p2', path: '/', lang,
    answer: ([key]) => {
      if (key === 'health') return health;
      if (key === 'overview') return { data: desk };
      if (key === 'project-task-wall' && pace) return { data: { wall: {}, digest: pace } };
      return {};
    } });
}

/** The task board opened at `href`, and the projects whose wall it asks for. */
function boardAt(href) {
  const [path, query] = href.split('?');
  assert.equal(path, '/tasks');
  const board = wallPage({ search: query });
  board.render();
  return { board, walls: [...new Set(board.queries.filter((q) => q.queryKey[0] === 'project-task-wall').map((q) => q.queryKey[1]))] };
}

test("the overview's project and a project's page each lead to its task board, by a button beside the page's other one", () => {
  const isLink = (node) => node.type === 'a';
  /** The one link a page shows in the task board's words, and the heading it stands in. */
  const toWall = (h) => {
    const title = h.load('components/layout/Header.tsx').pageTitle('/tasks', h.t.nav);
    const tree = h.render();
    const named = (node) => isLink(node) && textOf(node) === title;
    assert.equal(all(tree, named).length, 1, 'one way to the task board');
    const [header] = all(tree, (node) => node.type === 'header' && all(node, named).length > 0);
    assert.ok(header, 'in the heading');
    return { link: all(header, named)[0], header };
  };
  for (const lang of ['zh', 'en']) {
    // Given the overview with Beta picked, its week's pace read or not (yet)
    for (const pace of [digest, undefined]) {
      const h = deskPage({ lang, pace });
      // Then the way to Beta's board is the same button as the one that opens the project, just before it
      const { link, header } = toWall(h);
      const links = all(header, isLink);
      const open = links.findIndex((node) => textOf(node) === h.t.desk.openProject);
      assert.equal(links[open - 1], link, lang);
      assert.equal(link.props.className, links[open].props.className, lang);
      assert.deepEqual(boardAt(link.props.href).walls, ['p2'], lang);
      const p = h.t.desk.pace;
      const line = [p.created(6), p.closed(4), p.stale(1), p.failed(1)].join('');
      assert.equal(all(h.render(), (node) => node.type === 'p' && textOf(node) === line).length, pace ? 1 : 0, `${lang}: the pace line`);
    }
    // Given a project's page, Then its board is a button in the heading, and the line of facts says facts only
    const h = projectPage({ lang });
    const d = h.t.projectDetail;
    const { link } = toWall(h);
    assert.deepEqual(boardAt(link.props.href).walls, ['p1'], lang);
    assert.equal(all(h.render(), (node) => node.type === 'p' && textOf(node).startsWith(`${d.activeTeams} `)
      && textOf(node).endsWith(d.createdOn('2026/12/1'))).length, 1, lang);
  }
});

test("the overview's figures open that slice of the project's board, as on the project's page", () => {
  // Given the overview with Beta picked, two of its tasks in progress
  const h = deskPage();
  // When its in-progress figure is clicked
  control(h.render(), `2${h.t.desk.figures.doing}`, { exact: false }).props.onClick();
  // Then Beta's board opens, filtered to what is in progress
  assert.deepEqual(h.navigations, ['/tasks?project=p2&only=running']);
  const { board, walls } = boardAt(h.navigations[0]);
  assert.deepEqual(walls, ['p2']);
  assert.equal(all(board.render(), (node) => node.props['aria-label'] === board.t.tasks.clearFilter).length, 1, 'the filter is on');
});

test("old addresses of a project's page still open: a tab that is gone, or none, opens the teams", () => {
  for (const [search, tab] of [['', 'teams'], ['tab=teams', 'teams'], ['tab=history', 'teams'], ['tab=members', 'teams'],
    ['tab=usage', 'usage'], ['tab=ecosystem', 'ecosystem']]) {
    const h = projectPage({ search });
    const tabs = all(h.render(), (node) => node.props['data-tabs'] !== undefined)[0];
    assert.equal(tabs.props['data-tabs'], tab, search);
  }
  const h = projectPage();
  all(h.render(), (node) => node.props['data-tabs'] !== undefined)[0].props.onValueChange('usage');
  assert.equal(h.search().get('tab'), 'usage');
  all(h.render(), (node) => node.props['data-tabs'] !== undefined)[0].props.onValueChange('teams');
  assert.equal(h.search().get('tab'), null, 'the first tab is the bare address');
});
