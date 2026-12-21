// The pages for watching and working together (activity, meetings, agent templates, workflows,
// a session's lanes), as the user meets them: what the first screen answers, that every
// item and action the pages had is still on them (folded or moved, never dropped), that every write
// ends visibly in success and in refusal, and that no field, metric or code name stands for words.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { React, all, control, event, pageHarness, textOf } from './page-harness.mjs';

const h = React.createElement;
const ENTITIES = { '&amp;': '&', '&lt;': '<', '&gt;': '>', '&quot;': '"', '&#x27;': "'" };
/** What a page shows as text: no markup and no attributes (a hover is not shown text). */
const shownText = (html) => html.replace(/<[^>]*>/g, ' ').replace(/&(?:amp|lt|gt|quot|#x27);/g, (entity) => ENTITIES[entity]).replace(/\s+/g, ' ');
const SESSION = '01a2459f-53b0-7ac2-aec1-b93316b821b4';
const WHOLE_ID = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/;
/** Field, metric and code names a page may keep on hover, never in its text. */
const INTERNAL = ['ctx_last', 'ctx_watermark', 'usage_sum', 'tokens_metric', 'type_prefix', 'agent()', 'pipeline', '.map', 'hook+file'];
function assertPlainWords(html) {
  const text = shownText(html);
  for (const name of INTERNAL) assert.ok(!text.includes(name), `the page shows ${name}`);
  assert.ok(!WHOLE_ID.test(text), 'the page shows a whole id');
}
const projects = { data: { data: [{ id: 'p1', name: 'Alpha' }], total: 1 } };
const ago = (minutes) => new Date(Date.now() - minutes * 60_000).toISOString();
const byData = (attribute) => (node) => node.props?.[attribute] !== undefined;
const markdown = {
  'react-markdown': { __esModule: true, default: ({ children }) => h('div', { 'data-markdown': true }, children) },
  'remark-gfm': { __esModule: true, default: {} },
};

// ---------------------------------------------------------------- activity

const stored = (n, extra = {}) => ({ id: `e${n}`, type: 'cc.tool_use', source: `session:${SESSION}`, timestamp: ago(n),
  data: { tool_name: 'Bash', summary: `step ${n}`, agent_name: 'builder' }, ...extra });

/** As GET /api/analytics/agent-productivity answers. */
const ranking = { success: true, total: 1, total_activities: 9, limit: 20, offset: 0,
  data: [{ agent_id: 'a1', agent_name: 'builder', activity_count: 9, tools_used: 3, last_active: ago(5) }] };

function eventsPage({ search = '', events = [] } = {}) {
  return pageHarness({
    entry: 'pages/ActivityPage.tsx', exportName: 'ActivityPage', path: '/events', search,
    answer: ([key, what, teamId], query) => {
      if (key === 'health') return { data: { contract: { current: 99 } } };
      if (key === 'projects') return projects;
      if (key === 'events') return { data: { data: events, total: events.length } };
      if (key === 'team-names') return query.enabled === false ? {} : { data: { data: [{ id: 't1', name: 'Core' }], total: 1 } };
      if (what === 'tool-usage') return { data: [{ tool_name: 'Bash', count: teamId ? 3 : 30 }] };
      if (what === 'agent-productivity') return { data: ranking };
      if (what === 'timeline') return { data: [{ hour: ago(60), count: 4 }] };
      return {};
    },
  });
}
const eventsQuery = (page) => page.queries.filter(({ queryKey: [key] }) => key === 'events').at(-1).queryKey[1];
/** The scope of the last analytics read of a kind: [team, project]. */
const analyticsScope = (page, what) => page.queries.filter(({ queryKey }) => queryKey[0] === 'analytics' && queryKey[1] === what)
  .at(-1).queryKey.slice(2, 4);

test('events read as rows of time, kind, what and who; the kind and the project are in the address', () => {
  const page = eventsPage({ search: 'type=cc&project=p1', events: [stored(1), stored(2, { type: 'cc.tool_failed', data: { tool_name: 'Read', error: 'no such file' } })] });
  const tree = page.render();
  assert.deepEqual(eventsQuery(page), { type_prefix: 'cc.', source: undefined, limit: 50, project_id: 'p1', tool_calls: true });
  const rows = all(tree, byData('data-event-row'));
  assert.equal(rows.length, 2);
  const first = textOf(rows[0]);
  assert.ok(first.includes(page.t.events.types['cc.tool_use']) && first.includes('Bash') && first.includes('step 1'));
  assert.ok(first.includes('builder') && first.includes(`${page.t.events.sources.session} 01a2459f`), first);
  // The kind's own name and the whole source stay a hover away.
  assert.ok(all(rows[0], (node) => node.props?.title === 'cc.tool_use').length === 1);
  assert.ok(all(rows[0], (node) => node.props?.title === `session:${SESSION}`).length === 1);
  assert.ok(textOf(rows[1]).includes(page.t.events.types['cc.tool_failed']) && textOf(rows[1]).includes('no such file'));
  // Everything the bar had: project, kind, source search, how many and whether pushes arrive.
  assert.equal(all(tree, (node) => node.props?.['data-select'] === 'p1').length, 1);
  assert.equal(all(tree, (node) => node.props?.['data-select'] === 'cc').length, 1);
  assert.equal(all(tree, (node) => node.type === 'input' && node.props['aria-label'] === page.t.events.searchSource).length, 1);
  const text = textOf(tree);
  assert.ok(text.includes(page.t.events.count(2)) && text.includes(page.t.events.offline));
  assertPlainWords(page.html());
});

test('an event row unfolds its whole record, and the earlier ones come fifty at a time', () => {
  const page = eventsPage({ events: Array.from({ length: 50 }, (_, n) => stored(n + 1)) });
  let tree = page.render();
  assert.equal(all(tree, (node) => node.type === 'pre').length, 0);
  all(tree, byData('data-event-row'))[0].props.onClick();
  tree = page.render();
  const raw = all(tree, (node) => node.type === 'pre');
  assert.equal(raw.length, 1);
  assert.ok(textOf(raw[0]).includes('cc.tool_use') && textOf(raw[0]).includes(`session:${SESSION}`) && textOf(raw[0]).includes('"summary": "step 1"'));
  control(tree, page.t.events.earlier).props.onClick();
  page.render();
  assert.equal(eventsQuery(page).limit, 100);
});

test('an exact kind from a link is asked as it is and offered by its name', () => {
  const page = eventsPage({ search: 'type=cc.tool_failed' });
  const tree = page.render();
  assert.deepEqual(eventsQuery(page), { type: 'cc.tool_failed', source: undefined, limit: 50, project_id: undefined, tool_calls: true });
  assert.ok(all(tree, (node) => node.type === 'option' && node.props.value === 'cc.tool_failed')
    .some((option) => textOf(option) === page.t.events.types['cc.tool_failed']));
  assert.ok(textOf(tree).includes(page.t.events.noEvents));
});

test('the activity page: the last day, the tools and the most active members above the events, one project for all of it', () => {
  // Given a project in the address, a day of activity, a tool, a member and an event
  const page = eventsPage({ search: 'project=p1', events: [stored(1)] });
  const a = page.t.analytics;
  // When the page opens
  const tree = page.render();
  // Then the summary comes first and the events below it
  const headings = all(tree, (node) => node.type === 'h2').map(textOf);
  const order = [a.glance, a.activityTimeline, a.toolDistribution, a.agentRanking, page.t.events.listLabel];
  assert.deepEqual(headings.map((heading) => order.findIndex((title) => heading.startsWith(title))), [0, 1, 2, 3, 4], headings.join(' | '));
  const text = textOf(tree);
  for (const part of [a.dayTotal(4), 'Bash', 'builder', a.activityCount(9), 'step 1']) assert.ok(text.includes(part), part);
  // and the one project picker scopes both halves
  assert.equal(all(tree, (node) => node.props?.['data-select'] === 'p1').length, 1);
  assert.equal(eventsQuery(page).project_id, 'p1');
  for (const what of ['tool-usage', 'agent-productivity']) assert.deepEqual(analyticsScope(page, what), [undefined, 'p1'], what);
  assertPlainWords(page.html());
});

test('on the activity page the team narrows the top half, the kind the events, and another project starts on every team', () => {
  const page = eventsPage({ search: 'project=p1' });
  const pickers = () => all(page.render(), (node) => node.props?.['data-select'] !== undefined);
  const [project, team, kind] = pickers();
  assert.deepEqual([project, team, kind].map((picker) => picker.props['data-select']), ['p1', '__all__', '__all__']);
  // When a team is picked: the summary is the team's, the events stay the project's
  team.props.onOpenChange(true);
  pickers()[1].props.onValueChange('t1');
  page.render();
  assert.deepEqual(analyticsScope(page, 'tool-usage'), ['t1', 'p1']);
  assert.deepEqual(eventsQuery(page), { source: undefined, limit: 50, project_id: 'p1', tool_calls: true });
  // When a kind is picked: the events narrow, the summary does not move
  pickers()[2].props.onValueChange('cc');
  page.render();
  assert.equal(page.search().get('type'), 'cc');
  assert.deepEqual(eventsQuery(page), { type_prefix: 'cc.', source: undefined, limit: 50, project_id: 'p1', tool_calls: true });
  assert.deepEqual(analyticsScope(page, 'agent-productivity'), ['t1', 'p1']);
  // When the project changes: a team belongs to one project, so the summary is every team's again
  pickers()[0].props.onValueChange('__all__');
  page.render();
  assert.equal(page.search().has('project'), false);
  assert.equal(page.search().get('type'), 'cc');
  for (const what of ['tool-usage', 'agent-productivity']) assert.deepEqual(analyticsScope(page, what), [undefined, undefined], what);
  assert.equal(pickers()[1].props['data-select'], '__all__');
});

test('old addresses lead on with their parameters: analytics to the activity page, failures to the task wall', () => {
  // Given a bookmark of an old address with its filters
  const seen = [];
  const moved = pageHarness({
    entry: 'components/shared/MovedTo.tsx', exportName: 'MovedTo', props: { path: '/events' },
    mocks: { 'react-router-dom': { useLocation: () => ({ pathname: '/analytics', search: '?project=p1&type=cc' }),
      Navigate: (props) => { seen.push(props); return null; } } },
  });
  // When it opens   Then it goes on to the new page, in place of the old one in the history, the filters kept
  moved.render();
  assert.deepEqual(seen, [{ to: { pathname: '/events', search: '?project=p1&type=cc' }, replace: true }]);
  const app = readFileSync(new URL('../src/App.tsx', import.meta.url), 'utf8');
  assert.match(app, /<Route path="analytics" element={<MovedTo path="\/events" \/>} \/>/);
  assert.match(app, /<Route path="failures" element={<MovedTo path="\/tasks" \/>} \/>/);
  assert.match(app, /<Route path="events" element={<ErrorBoundary><ActivityPage \/><\/ErrorBoundary>} \/>/);
  assert.doesNotMatch(app, /AnalyticsPage|FailuresPage|EventsPage/);
});

// ---------------------------------------------------------------- meetings

/** As the service answers a meeting (Meeting): a topic is one line, an agenda is kept as meta_json.agenda. */
const meeting = (id, extra = {}) => ({ id, team_id: 't1', topic: `Topic ${id}`, participants: ['a', 'b'], project_id: 'p1',
  meta_json: { agenda: 'What to settle\nby Friday', expected_participants: ['a', 'b'] },
  status: 'concluded', created_at: ago(90), concluded_at: ago(60), ...extra });

function meetingsPage({ search = '', meetings = [], api = async () => ({}) } = {}) {
  return pageHarness({
    entry: 'pages/MeetingsPage.tsx', exportName: 'MeetingsPage', path: '/meetings', search, api,
    answer: ([key, a], query) => {
      if (key === 'projects') return projects;
      if (key === 'meetings' && a === 'list') return { data: { data: meetings, total: meetings.length, by_status: { active: 1, concluded: 4 } } };
      if (key === 'team-names') return query.enabled === false ? {} : { data: { data: [{ id: 't1', name: 'Core' }], total: 1 } };
      return {};
    },
  });
}
const dialogOf = (tree) => all(tree, (node) => node.props?.role === 'dialog')[0];
const openDialog = (page) => all(page.render(), (node) => node.props?.className?.includes('d-btn solid'))[0].props.onClick();

/** Fills the new meeting's team, topic and agenda and presses create. */
function fillAndCreate(page, topic, agenda = '') {
  let dialog = dialogOf(page.render());
  all(dialog, (node) => node.props?.['data-select'] !== undefined)[0].props.onValueChange('t1');
  for (const [id, value] of [['meeting-topic', topic], ['meeting-agenda', agenda]]) {
    dialog = dialogOf(page.render());
    all(dialog, (node) => node.props?.id === id)[0].props.onChange(event(value));
  }
  dialog = dialogOf(page.render());
  const create = all(dialog, (node) => node.props?.onClick && textOf(node) === page.t.meetings.createMeeting);
  assert.equal(create.length, 1);
  create[0].props.onClick();
}

test('meetings show the ones going on, then the ended ones by their first line, with every count in the faces', () => {
  const page = meetingsPage({ search: 'status=', meetings: [meeting('m1', { status: 'active', concluded_at: null }), meeting('m2')] });
  const tree = page.render();
  const sections = all(tree, (node) => node.type === 'section').map((node) => node.props['aria-label']);
  assert.deepEqual(sections, [page.t.meetings.activeSection(1), page.t.meetings.concludedSection(4)]);
  const rows = all(tree, byData('data-meeting-row'));
  assert.deepEqual(rows.map((row) => row.props.href), ['/meetings/m1', '/meetings/m2']);
  assert.ok(textOf(rows[1]).startsWith('Topic m2') && !textOf(rows[1]).includes('What to settle'));
  const faces = all(tree, (node) => node.props?.['aria-pressed'] !== undefined).map(textOf);
  assert.deepEqual(faces, [page.t.meetings.all(5), page.t.meetings.active(1), page.t.meetings.concluded(4)]);
  // A team list is only read once a meeting is being started.
  assert.ok(page.queries.filter(({ queryKey: [key] }) => key === 'team-names').every(({ enabled }) => enabled === false));
  all(tree, (node) => node.props?.['aria-pressed'] === false)[0].props.onClick();
  assert.equal(page.search().get('status'), 'active');
});

test('a started meeting closes the dialog and says so; a refused one stays open with the reason', async (context) => {
  context.mock.timers.enable({ apis: ['setTimeout'] });
  const created = meetingsPage({ api: async () => ({ data: meeting('m9') }) });
  openDialog(created);
  created.render();
  assert.ok(created.queries.some(({ queryKey: [key], enabled }) => key === 'team-names' && enabled !== false));
  fillAndCreate(created, 'Pick a release day', '  who ships\nwho checks  ');
  await created.settle();
  const done = created.render();
  assert.equal(dialogOf(done), undefined);
  // The agenda goes in its own field, lines kept (the service keeps a topic to one line).
  assert.deepEqual(created.calls.at(-1), { path: '/api/teams/t1/meetings', method: 'POST',
    body: { topic: 'Pick a release day', participants: [], agenda: 'who ships\nwho checks' } });
  assert.ok(textOf(all(done, (node) => node.props?.role === 'status')[0]).includes(created.t.meetings.created('Pick a release day')));

  const refused = meetingsPage({ api: async () => { throw new Error('team is gone'); } });
  openDialog(refused);
  fillAndCreate(refused, 'Pick a release day');
  await refused.settle();
  const still = dialogOf(refused.render());
  assert.ok(still, 'the dialog stays open');
  assert.equal(textOf(all(still, (node) => node.props?.role === 'alert')[0]), refused.t.common.submitFailed('team is gone'));
});

test('a meeting reads its title, what it is about, who and how long, then what was said round by round', () => {
  const long = Array.from({ length: 20 }, (_, n) => `line ${n}`).join('\n');
  const page = pageHarness({
    entry: 'pages/MeetingDetailPage.tsx', exportName: 'MeetingDetailPage', path: '/meetings/m1', params: { meetingId: 'm1' }, mocks: markdown,
    answer: ([, id, part]) => (part === 'messages'
      ? { data: { data: [
        { id: 'x1', meeting_id: id, agent_id: 'a', agent_name: 'critic', content: 'short', round_number: 1, timestamp: ago(80) },
        { id: 'x2', meeting_id: id, agent_id: 'b', agent_name: 'advocate', content: long, round_number: 2, timestamp: ago(70) }], total: 2 } }
      : { data: { data: meeting('m1') } }),
  });
  let tree = page.render();
  const d = page.t.meetingDetail;
  assert.equal(textOf(all(tree, (node) => node.type === 'h2')[0]), 'Topic m1');
  assert.deepEqual(all(tree, (node) => node.props?.className === 'd-agenda').map(textOf), ['What to settle\nby Friday']);
  const text = textOf(tree);
  for (const part of [d.participants(2), d.rounds(2), d.round(1), d.round(2), 'critic', 'advocate']) assert.ok(text.includes(part), part);
  assert.equal(all(tree, (node) => node.type === 'a')[0].props.href, '/meetings');
  // A long message shows its start until it is opened.
  control(tree, d.wholeMessage).props.onClick();
  tree = page.render();
  assert.equal(all(tree, (node) => node.props?.className?.includes?.('folded')).length, 0);
  assert.ok(textOf(tree).includes(d.foldMessage));
});

test('a meeting without an agenda shows none; a long one is folded under its name', () => {
  const detail = (meta_json) => pageHarness({
    entry: 'pages/MeetingDetailPage.tsx', exportName: 'MeetingDetailPage', params: { meetingId: 'm1' }, mocks: markdown,
    answer: ([, , part]) => (part === 'messages' ? { data: { data: [], total: 0 } } : { data: { data: meeting('m1', { meta_json }) } }),
  });
  assert.equal(all(detail({ expected_participants: ['a'] }).render(), (node) => node.props?.className === 'd-agenda').length, 0);
  const long = 'a point to settle, '.repeat(30);
  const page = detail({ agenda: long });
  const folds = all(page.render(), (node) => node.type === 'details');
  assert.equal(folds.length, 1);
  assert.ok(textOf(folds[0]).includes(page.t.meetingDetail.agenda) && textOf(folds[0]).includes(long.trim()));
});

test('a meeting whose messages fail to load says so instead of "no messages"', () => {
  const page = pageHarness({
    entry: 'pages/MeetingDetailPage.tsx', exportName: 'MeetingDetailPage', params: { meetingId: 'm1' }, mocks: markdown,
    answer: ([, , part]) => (part === 'messages' ? { error: new Error('down') } : { data: { data: meeting('m1') } }),
  });
  const text = textOf(page.render());
  assert.ok(text.includes(page.t.meetingDetail.loadFailed('down')));
  assert.ok(!text.includes(page.t.meetingDetail.noMessages));
});

// ---------------------------------------------------------------- agent templates

const template = (filename, extra = {}) => ({ filename, name: filename.replace('.md', ''), description: `${filename} does work`,
  model: 'opus', color: 'blue', prompt: `# ${filename}`, ...extra });

function agentsPage({ search = '', problem = null, api = async () => ({}) } = {}) {
  return pageHarness({
    entry: 'pages/AgentsPage.tsx', exportName: 'AgentsPage', path: '/agents', search, api,
    answer: ([key]) => (key === 'agent-templates-config'
      ? { data: { data: [template('team-member.md'), template('builder.md'), template('support-meeting-facilitator.md')], problem } } : {}),
  });
}

test('agent templates list by group with their model; one opens beside the list by the address', () => {
  const page = agentsPage({ search: 'template=builder.md', problem: 'Some shipped templates are missing' });
  const tree = page.render();
  const a = page.t.agents;
  const rows = all(tree, byData('data-template-row'));
  assert.equal(rows.length, 3);
  assert.deepEqual(rows.filter((row) => row.props['aria-pressed']).map(textOf), ['builderbuilder.md does workopus']);
  assert.ok(all(rows[0], (node) => node.props?.title === a.modelOpus).length === 1, 'the model by its name on hover');
  const editor = all(tree, (node) => node.type === 'article')[0];
  assert.equal(editor.props['aria-label'], 'builder');
  for (const id of ['agent-description', 'agent-prompt']) assert.equal(all(editor, (node) => node.props?.id === id).length, 1);
  assert.equal(all(editor, (node) => node.props?.['data-select'] !== undefined).length, 2, 'model and colour');
  assert.ok(textOf(tree).includes('Some shipped templates are missing'));
  control(tree, a.backToList).props.onClick();
  assert.equal(page.search().has('template'), false);
});

test('saving a template says it was saved, or why it was not', async () => {
  const saved = agentsPage({ search: 'template=builder.md', api: async () => ({ data: template('builder.md') }) });
  all(saved.render(), (node) => node.props?.id === 'agent-description')[0].props.onChange(event('Builds things'));
  control(saved.render(), saved.t.agents.save).props.onClick();
  await saved.settle();
  const after = saved.render();
  assert.deepEqual(saved.calls.at(-1), { path: '/api/agents-config/builder.md', method: 'PUT',
    body: { name: 'builder', description: 'Builds things', model: 'opus', color: 'blue', prompt: '# builder.md' } });
  assert.equal(textOf(all(after, (node) => node.props?.role === 'status')[0]), saved.t.agents.saveSuccess);

  const refused = agentsPage({ search: 'template=builder.md', api: async () => { throw new Error('read-only file'); } });
  control(refused.render(), refused.t.agents.save).props.onClick();
  await refused.settle();
  assert.equal(textOf(all(refused.render(), (node) => node.props?.role === 'alert')[0]), refused.t.agents.saveFailed('read-only file'));
});

test('"saved" stands only for what the last save sent: a later edit, or one made while saving, takes it away', async () => {
  const page = agentsPage({ search: 'template=builder.md', api: async () => ({ data: template('builder.md') }) });
  const savedNote = () => all(page.render(), (node) => node.props?.role === 'status').map(textOf);
  const type = (id, value) => all(page.render(), (node) => node.props?.id === id)[0].props.onChange(event(value));
  type('agent-prompt', 'A');
  control(page.render(), page.t.agents.save).props.onClick();
  await page.settle();
  assert.deepEqual(savedNote(), [page.t.agents.saveSuccess]);
  type('agent-prompt', 'B');
  assert.deepEqual(savedNote(), [], 'B was never sent');
  // Back to what was sent, it is saved again.
  type('agent-prompt', 'A');
  assert.deepEqual(savedNote(), [page.t.agents.saveSuccess]);
  // An edit made while the save is on its way is not part of it.
  type('agent-prompt', 'C');
  control(page.render(), page.t.agents.save).props.onClick();
  type('agent-prompt', 'D');
  await page.settle();
  assert.equal(page.calls.at(-1).body.prompt, 'C');
  assert.deepEqual(savedNote(), []);
  all(page.render(), (node) => node.props?.['data-select'] === 'opus')[0].props.onValueChange('sonnet');
  type('agent-prompt', 'C');
  assert.deepEqual(savedNote(), [], 'the model changed since');
});

// ---------------------------------------------------------------- workflows

const run = (wf_id, extra = {}) => ({ wf_id, name: wf_id, status: 'completed', source: 'hook+file', project_id: 'p1', team_id: 'team-9',
  phases: [{ title: 'Draft' }, { title: 'Review' }], agent_count: 4, planned_agent_count: 2, dynamic_nodes: 1,
  total_tokens: 41_300, live_tokens: 0, total_tool_calls: 146, duration_ms: 65 * 60_000, started_at: ago(70), completed_at: ago(5), ...extra });

/** The workflows page; the list answers as the service does, cut at the asked limit (50 unless asked). */
function workflowsPage({ search = '', runs = [], api = async () => ({}) } = {}) {
  return pageHarness({
    entry: 'pages/WorkflowsPage.tsx', exportName: 'WorkflowsPage', path: '/workflows', search, api,
    answer: ([key, filters]) => (key === 'projects' ? projects
      : key === 'workflows' ? { data: runs.filter((one) => !filters.status || one.status === filters.status).slice(0, filters.limit ?? 50) } : {}),
  });
}
/** What POST /api/workflows/reconcile answers (WorkflowReconcileResult). */
const reconciled = (counts) => ({ success: true, ingested: 0, updated: 0, errors: 0, scanned: 0, ...counts });
const toastOf = (page) => textOf(all(page.render(), (node) => node.props?.role === 'status')[0]);

test('workflow runs show the running ones first, each with its phases, agents, plan, figures, all in words', () => {
  const page = workflowsPage({ runs: [run('done-1'), run('live-1', { status: 'running', live_tokens: 1200 })] });
  const tree = page.render();
  const w = page.t.workflows;
  assert.deepEqual(all(tree, (node) => node.type === 'section').map((node) => node.props['aria-label']), [w.liveSection, w.recentSection]);
  const rows = all(tree, byData('data-workflow-row'));
  assert.deepEqual(rows.map((row) => row.props.href), ['/workflows/live-1', '/workflows/done-1']);
  const done = textOf(rows[1]);
  for (const part of ['Draft › Review', w.agentsCount(4), `${w.plannedPrefix} ≥2`, '41.3K', page.t.metricBadge.ctxLastShort, w.toolCalls(146), '1h 5m'])
    assert.ok(done.includes(part), part);
  assert.ok(textOf(rows[0]).includes('≈1.2K'), 'a running one is an estimate');
  assert.ok(rows[1].props.title.includes(`${w.source}: ${w.sources['hook+file']}`));
  assert.ok(control(tree, w.reconcile).props.title === w.reconcileHint);
  assertPlainWords(page.html());
  for (const hint of [w.plannedDynamicHint(3), w.plannedStaticHint, w.plannedUnknownHint]) assertPlainWords(hint);
});

test('syncing the runs says what it added and updated, what it could not read, or why it failed', async (context) => {
  context.mock.timers.enable({ apis: ['setTimeout'] });
  const sync = async (answer) => {
    const page = workflowsPage({ api: async () => answer });
    control(page.render(), page.t.workflows.reconcile).props.onClick();
    await page.settle();
    assert.deepEqual(page.calls.at(-1), { path: '/api/workflows/reconcile', method: 'POST', body: {} });
    return toastOf(page);
  };
  const w = workflowsPage().t.workflows;
  assert.equal(await sync(reconciled({ ingested: 2, updated: 1, scanned: 9 })), w.synced(2, 1));
  // The service answers 200 with the files it failed on counted: they are said, not taken for "no change".
  assert.equal(await sync(reconciled({ ingested: 1, errors: 2, scanned: 9 })), w.syncedWithErrors(1, 0, 2));
  assert.equal(await sync(reconciled({ errors: 2, scanned: 2 })), w.syncReadNothing(2));
  assert.equal(await sync(reconciled({})), w.noRunFiles);

  const failed = workflowsPage({ api: async () => { throw new Error('no run files'); } });
  control(failed.render(), failed.t.workflows.reconcile).props.onClick();
  await failed.settle();
  assert.equal(toastOf(failed), failed.t.workflows.syncFailed('no run files'));
});

test('earlier runs are offered whenever the list came back full, whichever group its runs fall in', () => {
  for (const status of ['interrupted', 'running', 'completed', '']) {
    const runs = Array.from({ length: 120 }, (_, n) => run(`wf-${n}`, { status: status || (n % 2 ? 'running' : 'completed') }));
    const page = workflowsPage({ search: status ? `status=${status}` : '', runs });
    control(page.render(), page.t.workflows.earlier).props.onClick();
    const tree = page.render();
    assert.equal(all(tree, byData('data-workflow-row')).length, 100, status);
    control(tree, page.t.workflows.earlier).props.onClick();
    assert.equal(all(page.render(), byData('data-workflow-row')).length, 120, status);
    // The last page was not full: nothing earlier.
    assert.equal(all(page.render(), (node) => textOf(node) === page.t.workflows.earlier && node.props?.onClick).length, 0, status);
  }
});

test('a workflow run opens on its status, figures and summary, and links to its project, not to a team as one', () => {
  const page = pageHarness({
    entry: 'pages/WorkflowsPage.tsx', exportName: 'WorkflowDetailPage', path: '/workflows/done-1', params: { wfId: 'done-1' },
    answer: ([, id, part]) => (part === 'agents' ? { data: [] } : { data: run(id, { summary: 'All found' }) }),
  });
  const tree = page.render();
  const w = page.t.workflows;
  const links = all(tree, (node) => node.type === 'a').map((node) => node.props.href);
  assert.ok(links.includes('/workflows') && links.includes('/projects/p1') && !links.includes('/projects/team-9'));
  const text = textOf(tree);
  for (const part of ['41.3K', page.t.metricBadge.ctxLastShort, w.totalToolCalls, '146', w.duration, w.agentsActual, 'All found', w.runInfo, w.swimLane, w.agentList])
    assert.ok(text.includes(part), part);
  // With no agent yet the phases are what the lanes can show.
  assert.ok(text.includes('Draft › Review'));
  assertPlainWords(page.html());
});

// ---------------------------------------------------------------- a session's lanes

test('a session reads by its title with a short id, the way back to its project and its window', () => {
  const lanes = { window: { start: ago(360), end: ago(0) }, complete: true, lanes: [], workflow_runs: [],
    sessions: [{ session_id: SESSION, project_id: 'p1', title: 'Release checks', leader_name: 'Leader', state: 'ended', idle_ms: null, harness: 'codex' }],
    totals: { lanes_total: 12, lanes_in_window: 0, peak_concurrency: 3, lanes_measured: 0 } };
  const page = pageHarness({
    entry: 'pages/SessionLanesPage.tsx', exportName: 'SessionLanesPage', path: `/sessions/${SESSION}`, params: { sessionId: SESSION },
    answer: ([key, part]) => (key === 'execution' && part === 'lanes' ? { data: { pages: [lanes] } } : {}),
    // The drawer (a sheet of the UI kit) opens on a lane; none is open here.
    mocks: { '@/components/execution/LaneDetailDrawer': { LaneDetailDrawer: () => null } },
  });
  const tree = page.render();
  const e = page.t.execution;
  assert.equal(textOf(all(tree, (node) => node.type === 'h2')[0]), 'Release checks');
  assert.equal(all(tree, (node) => node.type === 'a')[0].props.href, '/projects/p1');
  const text = textOf(tree);
  for (const part of ['Codex', '01a2459f', e.footer(12, 0), e.peak(3), e.emptyWindow, e.earlier, e.later, e.span1h, e.spanAll, e.latest, e.lanesView, e.ledgerView])
    assert.ok(text.includes(part), part);
  assertPlainWords(page.html());
  control(tree, e.spanAll).props.onClick();
  assert.equal(page.search().get('span'), 'all');
});

test("a session's finished ones alone: the address asks for them, another window keeps it, one click shows everyone", async () => {
  const lanes = { window: { start: ago(360), end: ago(0) }, complete: true, lanes: [], workflow_runs: [], next_cursor: null,
    sessions: [{ session_id: SESSION, project_id: 'p1', title: 'Release checks', leader_name: 'Leader', state: 'ended', idle_ms: null, harness: 'codex' }],
    totals: { lanes_total: 12, lanes_in_window: 8, peak_concurrency: 3, lanes_measured: 0 } };
  const page = pageHarness({
    entry: 'pages/SessionLanesPage.tsx', exportName: 'SessionLanesPage', path: `/sessions/${SESSION}`, params: { sessionId: SESSION },
    search: 'span=all&only=finished',
    answer: ([key, part]) => (key === 'execution' && part === 'lanes' ? { data: { pages: [lanes] } } : {}),
    mocks: { '@/components/execution/LaneDetailDrawer': { LaneDetailDrawer: () => null } },
  });
  const e = page.t.execution;
  const tree = page.render();
  await page.queries.find((query) => query.queryKey[0] === 'execution').queryFn({ pageParam: undefined });
  assert.equal(new URL(page.calls.at(-1).path, 'http://x').searchParams.get('finished_only'), 'true');
  control(tree, e.span6h).props.onClick();
  assert.equal(page.search().get('only'), 'finished', 'another window keeps the finished ones');
  control(page.render(), e.everyMember).props.onClick();
  assert.equal(page.search().get('only'), null);
  // Without it, every member is asked for.
  const everyone = pageHarness({
    entry: 'pages/SessionLanesPage.tsx', exportName: 'SessionLanesPage', path: `/sessions/${SESSION}`, params: { sessionId: SESSION },
    answer: ([key, part]) => (key === 'execution' && part === 'lanes' ? { data: { pages: [lanes] } } : {}),
    mocks: { '@/components/execution/LaneDetailDrawer': { LaneDetailDrawer: () => null } },
  });
  assert.ok(!textOf(everyone.render()).includes(e.onlyFinished));
  await everyone.queries.find((query) => query.queryKey[0] === 'execution').queryFn({ pageParam: undefined });
  assert.equal(new URL(everyone.calls.at(-1).path, 'http://x').searchParams.get('finished_only'), null);
});
