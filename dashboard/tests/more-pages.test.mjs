// The pages behind "more", second half: activity, pending, prompts, the ecosystem and its pages,
// the workflow assets, and three small things (the plan page's price line, the imported computers'
// project picker, the desk's unused styles). Each page keeps every fact and action it had; writes
// say how they went; nothing on them is worded for an agent.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync, statSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { React, all, control, levelTags, pageHarness, textOf } from './page-harness.mjs';

const SRC = fileURLToPath(new URL('../src/', import.meta.url));
const unescape = (html) => html.replace(/&#x27;/g, "'").replace(/&quot;/g, '"').replace(/&gt;/g, '>').replace(/&lt;/g, '<').replace(/&amp;/g, '&');

/** Every source file under src/, its text. */
function sources(dir = SRC, found = []) {
  for (const name of readdirSync(dir)) {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) sources(path, found);
    else if (/\.tsx?$/.test(name)) found.push(readFileSync(path, 'utf8'));
  }
  return found;
}

const todo = (what) => assert.fail(`not built yet: ${what}`);

const tools = [['Bash', 900], ['Edit', 300], ['Read', 200], ['mcp__ai-team-os__task_memo_add', 120], ['Write', 90], ['Grep', 80],
  ['Glob', 60], ['WebFetch', 50], ['WebSearch', 40], ['SendMessage', 30], ['Agent', 20]].map(([tool_name, count]) => ({ tool_name, count }));
function activity() {
  const answer = (key) => {
    if (key[0] === 'health') return { data: { contract: { current: 99 } } };
    if (key[0] === 'projects') return { data: { data: [] } };
    if (key[1] === 'tool-usage') return { data: tools };
    if (key[1] === 'agent-productivity') return { data: { success: true, total: 1, total_activities: 9, limit: 20, offset: 0,
      data: [{ agent_id: 'a1b2c3d4-0000-4000-8000-000000000002', agent_name: 'Codex Leader', activity_count: 9, tools_used: 3,
        last_active: '2026-10-13T10:00:00+00:00' }] } };
    if (key[1] === 'timeline') return { data: [{ hour: '2026-10-13T10:00:00+00:00', count: 4 }, { hour: '2026-10-13T11:00:00+00:00', count: 6 }] };
    return {};
  };
  return pageHarness({ entry: 'pages/ActivityPage.tsx', exportName: 'ActivityPage', answer, path: '/events' });
}

test('activity: the day, the tools and the most active members, the long tool list folded', () => {
  // Given eleven tools, one agent and two hours of activity
  const h = activity();
  const t = h.t.analytics;
  // When the page opens
  const html = unescape(h.html());
  // Then the day shows, each hour on this computer's clock, its count on hover
  assert.ok(html.includes(t.dayTotal(10)));
  const local = new Date('2026-10-13T10:00:00+00:00').getHours();
  assert.ok(html.includes(`title="${t.timeTooltip(local, 4)}"`), 'hour hover');
  // the tools: eight, the rest folded with their number; an MCP tool by its own name, the full one on hover
  assert.ok(html.includes(t.toolKinds(11)) && html.includes(t.moreTools(3)));
  assert.ok(html.includes('title="mcp__ai-team-os__task_memo_add"') && html.includes('>task_memo_add<'));
  assert.ok(!html.includes('>WebSearch<'), 'folded');
  control(h.render(), t.moreTools(3)).props.onClick();
  assert.ok(unescape(h.html()).includes('>Agent<'), 'unfolded');
  // the most active members, each with its activity, tools and last time
  for (const text of [t.agentRanking, 'Codex Leader', t.activityCount(9), t.toolKinds(3)]) {
    assert.ok(html.includes(text), text);
  }
  // an agent's whole id only on hover
  assert.ok(html.includes('title="a1b2c3d4-0000-4000-8000-000000000002"'));
  assert.doesNotMatch(html.replace(/title="[^"]*"/g, ''), /[0-9a-f]{8}-[0-9a-f]{4}-/);
});

const summary = (notices, briefings, tasks) => ({ notices, briefings, tasks, total: notices + briefings + tasks,
  top_count: 0, others: 0, top: null, language: 'zh' });
const notice = (key, kind, line, extra = {}) => ({ key, catalog_id: key.split(':')[0], design_number: 'E14', kind, color: '', severity: '',
  status: 'active', variant: '', user_line: `[AI Team OS] ${line}`, action: '', project_id: '', session_id: '', host: '', source: 'api_version',
  folder: '/w/here', first_seen_at: '2026-10-28T01:00:00Z', last_seen_at: '2026-10-28T02:00:00Z', cleared_at: null, snoozed_until: null,
  last_delivery: { event: 'SessionStart', emitted_at: '2026-10-28T02:00:00Z', claimed_at: null }, ...extra });
const briefing = (id, extra = {}) => ({ id, title: `Decide ${id}`, description: 'what it is about', options: 'A or B',
  recommendation: 'A', resolution: '', urgency: 'high', status: 'pending', project_id: 'p1', tags: ['install'],
  created_at: '2026-10-28T01:00:00Z', resolved_at: null, ...extra });

/** The pending page against a summary, notices and briefings; writes answer with `write`. */
function pending({ counts = summary(1, 1, 2), notices = [notice('api_version_stale:1', 'action', '服务仍在运行 v1')],
  briefings = [briefing('b1')], search = '', lang = 'zh', write = async () => ({ success: true }) } = {}) {
  const answer = (key) => {
    // Each may be a function, read at every render: what the service answers after a refresh.
    const now = (value) => (typeof value === 'function' ? value() : value);
    if (key[0] === 'notices' && key[1] === 'summary') {
      const figures = now(counts);
      return figures instanceof Error ? { error: figures } : { data: figures };
    }
    if (key[0] === 'notices' && key[1] === 'list') {
      const rows = now(notices);
      return { data: { items: rows, total: Math.max(rows.length, now(counts)?.notices ?? 0), limit: 50, offset: 0, language: 'zh' } };
    }
    if (key[0] === 'briefings') return { data: { items: now(briefings), total: now(briefings).length } };
    if (key[0] === 'projects') return { data: { data: [{ id: 'p1', name: 'Project One', root_path: '/p1' }] } };
    if (key[0] === 'tasks' || String(key[0]).includes('waiting')) return { data: { data: [] } };
    return {};
  };
  return pageHarness({ entry: 'pages/BriefingsPage.tsx', exportName: 'BriefingsPage', answer, search, path: '/briefings', lang,
    api: async (path, options) => (options?.method && options.method !== 'GET' ? write(path, options) : {}),
    mocks: { '@/components/tasks/WaitingUserTasks': { WaitingUserTasks: () => 'waiting-tasks' } } });
}

test('pending: three figures as the rail counts them pick what the page lists', () => {
  // Given the summary the rail reads: no notice, no decision, two tasks waiting on the user
  const h = pending({ counts: summary(0, 0, 2), notices: [], briefings: [] });
  const t = h.t;
  // When the page opens, Then the figures are the rail's and the first kind with rows is listed
  let html = h.html();
  for (const label of [t.notices.tabNotices, t.notices.tabDecisions, t.taskManage.waitingTitle]) assert.ok(html.includes(label), label);
  assert.ok(html.includes('waiting-tasks'), 'the tasks are listed first when only they wait');
  assert.equal(all(h.render(), (node) => node.props['aria-pressed'] === true && node.props.className?.includes('d-fig')).length, 1);
  // When the decisions figure is pressed, Then the decisions are listed, real ones only, and the address says so
  control(h.render(), t.notices.tabDecisions, { exact: false }).props.onClick();
  assert.equal(h.search().get('view'), 'decisions');
  html = h.html();
  assert.ok(html.includes(t.briefings.noItems));
  const asked = h.queries.filter((query) => query.queryKey[0] === 'briefings').at(-1);
  assert.deepEqual(asked.queryKey, ['briefings', 'pending', '', '', true]);
  // With notices waiting, they come first; their list is the rail's rule
  const notices = pending();
  assert.ok(notices.html().includes('服务仍在运行 v1'));
  assert.deepEqual(notices.queries.filter((q) => q.queryKey[1] === 'list').map((q) => q.queryKey[2]), [{ status: 'waiting', language: 'zh' }]);
});

test('pending: a refresh of the figures keeps the view the user is writing in', () => {
  // Given the page opened from the rail with nothing in the address, one decision and nothing else waiting
  let counts = summary(0, 1, 0);
  const h = pending({ counts: () => counts });
  const t = h.t.briefings;
  const decisionsShown = () => all(h.render(), (node) => node.props?.['aria-label'] === h.t.notices.tabDecisions).length === 1;
  assert.ok(decisionsShown(), 'the first kind with something waiting is listed');
  // When the user starts writing a decision
  control(h.render(), t.resolve).props.onClick();
  all(h.render(), (node) => node.type === 'textarea')[0].props.onChange({ target: { value: 'take A' } });
  // And a refresh of the figures brings a new notice, then takes the decision away elsewhere
  for (const next of [summary(1, 1, 0), summary(2, 0, 3)]) {
    counts = next;
    // Then the page stays on the decisions, with the dialog and the draft
    assert.ok(decisionsShown(), JSON.stringify(next));
    const [textarea] = all(h.render(), (node) => node.type === 'textarea');
    assert.equal(textarea?.props.value, 'take A');
  }
  assert.equal(h.search().get('view'), null, 'the address is left as the user had it');
});

test('pending: the figures not read yet list nothing, and pick nothing for good', () => {
  // Given the figures have not answered yet
  let counts;
  const h = pending({ counts: () => counts });
  // Then no list is asked for on a guess
  h.html();
  assert.deepEqual(h.queries.filter((q) => q.enabled !== false && ['briefings', 'task-wall'].includes(q.queryKey[0])
    || (q.queryKey[0] === 'notices' && q.queryKey[1] === 'list')), []);
  // When they answer, Then the first kind with something waiting is listed
  counts = summary(0, 0, 2);
  assert.ok(h.html().includes('waiting-tasks'));
  // And when they say otherwise later, the list stays
  counts = summary(3, 1, 2);
  assert.ok(h.html().includes('waiting-tasks'));
});

test('pending: figures that fail to load say so, and the view is chosen from the first that load', () => {
  // Given the figures fail to load when the page opens from the rail
  let counts = new Error('service unreachable');
  const h = pending({ counts: () => counts });
  const t = h.t;
  // Then the failure shows, and no list is chosen on it
  let html = h.html();
  assert.ok(html.includes(t.common.loadFailed('service unreachable')));
  assert.ok(!html.includes(t.notices.noNotices) && !html.includes('waiting-tasks'));
  assert.equal(all(h.render(), (node) => [t.notices.tabNotices, t.notices.tabDecisions].includes(node.props?.['aria-label'])
    && node.type === 'section').length, 0);
  // When they load, one decision waiting, Then the decisions open and the failure is gone
  counts = summary(0, 1, 0);
  html = h.html();
  assert.equal(all(h.render(), (node) => node.props?.['aria-label'] === t.notices.tabDecisions).length, 1);
  assert.ok(!html.includes(t.common.loadFailed('service unreachable')));
});

test('pending: a view the user picked while the figures failed stays picked when they load', () => {
  // Given the figures fail, and the user picks the waiting tasks
  let counts = new Error('service unreachable');
  const h = pending({ counts: () => counts });
  h.html();
  all(h.render(), (node) => node.type === 'button' && textOf(node).includes(h.t.taskManage.waitingTitle))[0].props.onClick();
  assert.equal(h.search().get('view'), 'tasks');
  // When the figures load with notices waiting, Then the tasks stay listed
  counts = summary(3, 1, 2);
  assert.ok(h.html().includes('waiting-tasks'));
});

test('pending: a tag the user picked stays picked when a refresh takes its last decision away', () => {
  // Given two decisions, one tagged install, and the user narrows the list to install
  let rows = [briefing('b1'), briefing('b2', { tags: ['docs'] })];
  const h = pending({ search: 'view=decisions', briefings: () => rows });
  const t = h.t.briefings;
  const tagPicker = () => all(h.render(), (node) => node.props?.['data-select'] !== undefined
    && all(node, (child) => child.props?.['aria-label'] === t.allTags).length > 0)[0];
  tagPicker().props.onValueChange('install');
  assert.ok(h.html().includes('Decide b1') && !h.html().includes('Decide b2'));
  // When a refresh shows the install decision resolved elsewhere
  rows = [briefing('b2', { tags: ['docs'] })];
  // Then the list says nothing is left under install, instead of quietly showing every tag again
  const html = h.html();
  assert.equal(tagPicker().props['data-select'], 'install');
  assert.ok(html.includes(t.noItems) && !html.includes('Decide b2'));
  // When the user switches the status, Then the tag they picked still narrows the list until they pick another
  control(h.render(), t.tabResolved).props.onClick();
  assert.equal(tagPicker().props['data-select'], 'install');
  tagPicker().props.onValueChange('__all__');
  assert.ok(h.html().includes('Decide b2'));
});

test('pending: a notice list cut short of the count says how many it shows', () => {
  // Given 60 notices waiting, of which the list brings the newest 50
  const rows = Array.from({ length: 50 }, (_, n) => notice(`api_version_stale:${n}`, 'action', `line ${n}`));
  const h = pending({ counts: summary(60, 0, 0), notices: rows });
  // Then the page says the list is the newest 50 of 60
  assert.ok(h.html().includes(h.t.briefings.noticesShown(50, 60)));
  // And a list with every row says nothing more
  const whole = pending({ counts: summary(1, 0, 0) });
  assert.ok(!whole.html().includes(whole.t.briefings.noticesShown(1, 1)));
});

test('pending: a decision says how urgent it is the way a task says its priority', () => {
  // Given a decision of each urgency
  const decisions = [briefing('b-high'), briefing('b-medium', { urgency: 'medium' }), briefing('b-low', { urgency: 'low' })];
  const byText = (rows) => [...rows].sort((a, b) => a.text.localeCompare(b.text));
  for (const lang of ['zh', 'en']) {
    const h = pending({ search: 'view=decisions', briefings: decisions, lang });
    const words = h.t.briefings.urgency;
    // When the decisions show, Then urgent is the solid danger tag a critical task has, usual lights two bars, low one
    assert.deepEqual(byText(levelTags(h.render())), byText([
      { text: `!${words.high}`, critical: true, bars: 0, lit: 0 },
      { text: words.medium, critical: false, bars: 3, lit: 2 },
      { text: words.low, critical: false, bars: 3, lit: 1 },
    ]), lang);
  }
});

test('pending: resolving and dismissing a decision say how it went', async () => {
  // Given a pending decision with its options, recommendation and tag
  const writes = [];
  let refuse = false;
  const h = pending({ search: 'view=decisions', write: async (path, options) => {
    writes.push([path, JSON.parse(options.body ?? '{}')]);
    if (refuse) throw new Error('the service refused');
    return { data: briefing('b1', { status: 'resolved' }), message: 'ok' };
  } });
  const t = h.t.briefings;
  const html = unescape(h.html());
  for (const text of ['Decide b1', 'what it is about', 'A or B', t.options, t.recommendation, '#install', 'Project One', t.urgency.high]) {
    assert.ok(html.includes(text), text);
  }
  // When resolved with a decision, Then the dialog closes and the page says the decision was recorded
  control(h.render(), t.resolve).props.onClick();
  all(h.render(), (node) => node.type === 'textarea')[0].props.onChange({ target: { value: 'take A' } });
  control(h.render(), t.confirmResolve).props.onClick();
  await h.settle();
  assert.deepEqual(writes.at(-1), ['/api/leader-briefings/b1/resolve', { resolution: 'take A' }]);
  assert.equal(all(h.render(), (node) => node.props.role === 'dialog').length, 0);
  assert.ok(h.html().includes(t.resolved));
  // When the service refuses a resolution, Then the dialog stays with the reason
  refuse = true;
  control(h.render(), t.resolve).props.onClick();
  all(h.render(), (node) => node.type === 'textarea')[0].props.onChange({ target: { value: 'take B' } });
  control(h.render(), t.confirmResolve).props.onClick();
  await h.settle();
  const dialog = all(h.render(), (node) => node.props.role === 'dialog')[0];
  assert.ok(textOf(dialog).includes('the service refused'));
  control(h.render(), h.t.common.cancel).props.onClick();
  // When a dismissal is refused, Then the reason shows; when it goes through, the page says so
  control(h.render(), t.dismiss).props.onClick();
  await h.settle();
  assert.ok(h.html().includes(t.dismissFailed('the service refused')));
  refuse = false;
  control(h.render(), t.dismiss).props.onClick();
  await h.settle();
  assert.equal(writes.at(-1)[0], '/api/leader-briefings/b1/dismiss');
  const after = unescape(h.html());
  assert.ok(after.includes(t.dismissed('Decide b1')) && !after.includes(t.dismissFailed('the service refused')));
});

test('pending: a notice keeps its answers and facts; codes for agents sit in the hover', async () => {
  // Given a waiting notice with its source, host, folder and last delivery
  const writes = [];
  let refuse = false;
  const h = pending({ write: async (path) => { writes.push(path); if (refuse) throw new Error('gone'); return {}; } });
  const t = h.t.notices;
  const html = unescape(h.html());
  // Then its line, kind and times show, where it came from is folded in place, its codes only on hover
  for (const text of ['服务仍在运行 v1', t.kind.action, t.firstSeen, t.lastSeen, `${t.source}: api_version`, `${t.host}: ${t.hostAll}`,
    `${t.folder}: /w/here`, 'SessionStart', h.t.briefings.noticeDetails]) {
    assert.ok(html.includes(text), text);
  }
  assert.ok(html.includes('title="E14"'));
  assert.ok(!html.replace(/title="[^"]*"/g, '').includes('E14'), 'the design number is not in the text');
  // When answered, Then the page says so; when the answer is refused, the reason shows
  control(h.render(), t.snooze24).props.onClick();
  await h.settle();
  assert.equal(writes.at(-1), '/api/notices/api_version_stale:1/snooze?hours=24');
  assert.ok(h.html().includes(h.t.briefings.snoozed));
  refuse = true;
  control(h.render(), t.done).props.onClick();
  await h.settle();
  assert.match(writes.at(-1), /\/clear$/);
  assert.ok(h.html().includes(h.t.briefings.answerFailed('gone')));
});

const template = (name, extra = {}) => ({ template_name: name, total_activities: 12, success_count: 9, failure_count: 3,
  success_rate_pct: 75, avg_duration_ms: 2400, top_failure_reasons: ['timeout', 'bad input'], failure_lesson_count: 2, ...extra });

test('prompts: one title, figures and a row a template with every column', () => {
  // Given two templates, the less used first in the answer
  const answer = (key) => (key[0] === 'prompt-registry'
    ? { data: { success: true, total: 2, effectiveness: [template('reviewer', { total_activities: 3, success_rate_pct: 100 }), template('builder')] } } : {});
  const h = pageHarness({ entry: 'pages/PromptsPage.tsx', exportName: 'PromptsPage', answer, path: '/prompts' });
  // When the page opens
  const html = unescape(h.html());
  const t = h.t.prompts;
  // Then the header's title is the only one, the figures add up, and each template keeps every column
  assert.ok(!html.includes('<h1'), 'the frame has the title');
  for (const text of [t.trackedTemplates, t.totalUsage, t.avgSuccessRate, '>2<', '>15<', '87.5%',
    t.activities(12), t.successRate(75), t.avgDuration('2.4'), t.failureLessons(2), t.topFailure('timeout', 2)]) {
    assert.ok(html.includes(text), text);
  }
  assert.ok(html.includes('title="timeout\nbad input"'), 'every reason on hover');
  assert.ok(html.indexOf('builder') < html.indexOf('reviewer'), 'the most used first');
});

test('prompts: nothing counted shows dashes, a failed read says so', () => {
  const empty = pageHarness({ entry: 'pages/PromptsPage.tsx', exportName: 'PromptsPage',
    answer: () => ({ data: { success: true, total: 0, effectiveness: [] } }) });
  const html = empty.html();
  assert.ok(html.includes(empty.t.prompts.noTemplates));
  assert.doesNotMatch(html, />0</, 'no zero for what was not counted');
  const failed = pageHarness({ entry: 'pages/PromptsPage.tsx', exportName: 'PromptsPage',
    answer: () => ({ error: new Error('prompt unavailable'), isError: true }) });
  assert.match(failed.html(), /role="alert"[^>]*>[^<]*prompt unavailable/);
});

const claudeAssets = {
  roots: [{ id: 'r1', host: 'claude', path: '/cfg/rec', profile: 'rec', status: 'enrolled', this_machine: false,
    stopped: 'folder_missing', categories: ['project_memory'], enrolled_at: '2026-11-15T10:00:00Z',
    last_backup_at: '2026-11-15T10:05:00Z', backed_up: { project_memory: 512, skills: 5 },
    not_backed_up: { blocked: { total: 1, items: [{ rel_path: 'projects/-w/memory/notes.md', category: 'project_memory' }] } } }],
  pending_findings: { total: 1, items: [{ finding_id: 'f1', root_path: '/cfg/rec',
    rel_path: 'projects/-w/memory/notes.md', category: 'project_memory', rule: 'github_token', line: 3 }] },
  stored_bytes: 2048, warnings: [{ code: 'disk_low', free_ratio: 0.05 }], machine_refusal: 'refused here',
};
const codexAssets = { roots: [], pending_findings: { total: 0, items: [] }, stored_bytes: 0, warnings: [], machine_refusal: '' };

test('assets: one host at a time, every fact kept, no tool names', () => {
  // Given an enrolled Claude Code folder with a held-back file and a finding, and no Codex folder
  const answer = (key) => (key[0] === 'assets' ? { data: key[2] === 'claude' ? claudeAssets : codexAssets } : {});
  const h = pageHarness({ entry: 'pages/WorkflowAssetsPage.tsx', exportName: 'WorkflowAssetsPage', answer, path: '/assets' });
  const t = h.t.assets;
  // When the page opens, Claude Code's face is read and shown, Codex's is not read
  const html = unescape(h.html());
  assert.deepEqual(h.queries.filter((q) => q.queryKey[0] === 'assets').map((q) => q.queryKey[2]), ['claude']);
  for (const text of ['/cfg/rec', t.enrolled, t.otherMachine, `${t.profile}: rec`, t.lastBackup, t.category('project_memory'), '512',
    t.category('skills'), t.notBackedUp, t.state('blocked'), 'projects/-w/memory/notes.md', 'github_token', t.line(3), t.findings(1),
    t.findingsHint, t.diskLow(5), 'refused here', t.stopped('folder_missing'), t.stored('2.0 KB'), t.storedHint]) {
    assert.ok(html.includes(text), text);
  }
  assert.doesNotMatch(html, /asset_scan_resolve|asset_\w+\(/);
  // When Codex is picked, its face is read, and the choice is in the address
  control(h.render(), 'Codex').props.onClick();
  assert.equal(h.search().get('host'), 'codex');
  const codex = h.html();
  assert.ok(codex.includes(t.emptyCodex));
  assert.deepEqual(h.queries.filter((q) => q.queryKey[0] === 'assets').map((q) => q.queryKey[2]).at(-1), 'codex');
});

const daysAgo = (n) => new Date(Date.now() - n * 86_400_000).toISOString();
// What the service answers the ecosystem pages, recorded by tests/integration/api/test_ecosystem_page_answers.py.
const answers = JSON.parse(readFileSync(new URL('./fixtures/ecosystem-answers.json', import.meta.url), 'utf8'));
const listed = (id) => answers.list.profiles.find((profile) => profile.id === id);
const daysSince = (iso) => Math.floor((Date.now() - Date.parse(iso)) / 86_400_000);
const ecoMocks = {
  '@/components/ecosystem/EcosystemProjectFilter': { EcosystemProjectFilter: () => 'project-picker' },
  '@/context/ProjectContext': { useProject: () => ({ projectId: null, projectName: null }) },
};
/** The card of one repository in a rendered list. */
const card = (tree, name) => all(tree, (node) => node.type === 'li' && String(node.props?.className).includes('d-repo')
  && textOf(node).includes(name))[0];

/** The ecosystem list as the service answers it, the page one of 125; writes answer with `write`. */
function ecosystem(write = async () => ({ success: true })) {
  const answer = (key) => {
    if (key[1] === 'profiles') return { data: { ...answers.list, total: 125, has_more: true } };
    if (key[1] === 'scan-runs') return { data: { total: 2, data: [
      { id: 's1', strategy: 'incremental', scan_type: 'incremental', started_at: daysAgo(1), completed_at: daysAgo(1), status: 'completed',
        repos_added: 4, repos_updated: 20, metadata_changed_count: 3 },
      { id: 's2', strategy: 'full', scan_type: 'full', started_at: daysAgo(2), completed_at: null, status: 'failed', repos_added: 0, repos_updated: 0 },
    ] } };
    return {};
  };
  return pageHarness({ entry: 'pages/EcosystemListPage.tsx', exportName: 'EcosystemListPage', answer, path: '/ecosystem',
    api: async (path, options) => (options?.method === 'POST' ? write(path, options) : {}), mocks: ecoMocks });
}

test('ecosystem: figures, the latest scan, topics, filters and every card fact', async () => {
  // Given 125 repositories, of which the page holds six: researched; failing three fetches while its stage has not failed;
  // failed at the shallow scan and quiet; gone and waiting for a review; made private and archived; scanned, due a review
  let refuse = false;
  // The retry answers as the service does: what it cleared (tests/integration/api/test_ecosystem_page_answers.py)
  const h = ecosystem(async () => {
    if (refuse) throw new Error('rate limited');
    return { success: true, repo_id: 'repo-beta', repo_full_name: 'owner/beta', reason: 'manual_retry', fetch_failure_count: 0, last_fetch_error: '' };
  });
  const t = h.t.ecosystem;
  const html = unescape(h.html());
  // Then the four figures count over every repository, the count says how many of how many are shown
  for (const [label, value] of [[t.figTotal, 125], [t.figQueued, 4], [t.figResearched, 1], [t.figArchived, 1]]) {
    assert.match(html, new RegExp(`<dd class="num[^"]*">${value}</dd><dt[^>]*>${label}</dt>`), label);
  }
  assert.ok(html.includes(t.count(6, 125)));
  assert.ok(html.includes(t.range(1, 100, 125)) && html.includes(t.pageOf(1, 2)));
  // And the latest scan in a line, the earlier one folded
  for (const text of [t.latestScan, t.scanStatus.completed, t.strategy.incremental, t.added(4), t.updated(20), t.changed(3), t.earlierScans(1)]) {
    assert.ok(html.includes(text), text);
  }
  assert.ok(!html.includes(t.strategy.full), 'the earlier scan is folded');
  // And every card fact the list carries, each on its own card; the project picker and the links to batches and candidates
  const tree = h.render();
  const facts = {
    'owner/alpha': ['5.0k', 'Python', t.researched(1), 'alpha in one line', '+2', t.daysAgo(daysSince(listed('repo-alpha').last_commit_at))],
    'owner/beta': [t.fetchFailed, t.failures(3), 'GitHub answered 502 three times', t.retry],
    'owner/gamma': [t.fetchFailed, t.retry, t.quiet],
    'owner/delta': [t.deleted, t.needsReview],
    'owner/epsilon': [t.madePrivate, t.archived],
  };
  for (const [name, texts] of Object.entries(facts)) {
    for (const text of texts) assert.ok(textOf(card(tree, name)).includes(text), `${name}: ${text}`);
  }
  for (const [name, text] of [['owner/delta', t.fetchFailed], ['owner/epsilon', t.retry], ['owner/alpha', t.retry]]) {
    assert.ok(!textOf(card(tree, name)).includes(text), `${name} has no ${text}`);
  }
  for (const text of ['href="/ecosystem/repo-alpha"', t.researchedHint(1), 'title="claude, cli"', t.quietHint, 'project-picker',
    'href="/ecosystem/batches"', 'href="/ecosystem/research"', t.hotTopics]) {
    assert.ok(html.includes(text), text);
  }
  // And no card says what the list does not carry: the long shallow scan text is the repository page's
  assert.ok(!html.includes('What alpha is for, at length.'));
  // When a top topic is pressed, Then the page narrows to it in the browser without asking again
  const before = h.queries.filter((q) => q.queryKey[1] === 'profiles').at(-1).queryKey;
  const topic = (name) => all(h.render(), (node) => node.type === 'button' && node.props['aria-pressed'] !== undefined
    && textOf(node).replace(/[0-9]+$/, '') === name)[0];
  topic('agent').props.onClick();
  let after = unescape(h.html());
  assert.ok(after.includes(t.count(2, 125)), 'two carry agent');
  topic('memory').props.onClick();
  assert.deepEqual(h.queries.filter((q) => q.queryKey[1] === 'profiles').at(-1).queryKey, before);
  after = unescape(h.html());
  assert.ok(after.includes(t.count(2, 125)) && after.includes(t.topicsPicked(2)));
  // When the filters are cleared, Then the figures keep their counts
  control(h.render(), t.clearFilters).props.onClick();
  assert.deepEqual(h.queries.filter((q) => q.queryKey[1] === 'profiles').at(-1).queryKey[2], { limit: 100, facetCounts: true, offset: 0 });
  // When the retry of the repository whose fetches fail, its stage not failed, is refused, Then the reason shows on its card
  refuse = true;
  control(card(h.render(), 'owner/beta'), t.retry).props.onClick();
  await h.settle();
  assert.ok(textOf(card(h.render(), 'owner/beta')).includes(t.retryFailed('rate limited')));
  // When it goes through, the page says so
  refuse = false;
  control(card(h.render(), 'owner/beta'), t.retry).props.onClick();
  await h.settle();
  assert.equal(h.calls.at(-1).path, '/api/ecosystem/profiles/repo-beta/retry');
  const done = h.html();
  assert.ok(done.includes(t.retryDone) && done.includes(t.retried));
  // And it says only what was done: the failures cleared, not that a scan is queued or comes next
  const english = pageHarness({ entry: 'pages/EcosystemListPage.tsx', exportName: 'EcosystemListPage', answer: () => ({}), lang: 'en',
    mocks: ecoMocks }).t.ecosystem;
  for (const words of [t, english]) {
    assert.doesNotMatch(`${words.retried} ${words.retryDone}`, /排队|下一轮|重新抓取|queue|next shallow scan|fetches it again/i);
  }
});

test('ecosystem project picker: every word in the page language', () => {
  // Given one project and the picker with none picked, its menu laid out flat
  const menu = (tag) => ({ children, className: _c, align: _a, ...props }) => React.createElement(tag, props, children);
  const mocks = {
    '@/context/ProjectContext': { useProject: () => ({ projectId: null, projectName: null }) },
    '@/components/ui/dropdown-menu': { DropdownMenu: menu('div'), DropdownMenuTrigger: menu('button'), DropdownMenuContent: menu('div'),
      DropdownMenuItem: menu('div'), DropdownMenuSeparator: () => React.createElement('hr') },
  };
  const project = { id: 'p1', name: 'Aurora Web Platform', root_path: '' };
  for (const lang of ['zh', 'en']) {
    const h = pageHarness({ entry: 'components/ecosystem/EcosystemProjectFilter.tsx', exportName: 'EcosystemProjectFilter', lang, mocks,
      answer: (key) => (key[0] === 'projects' ? { data: { data: [project] } } : {}) });
    // When it shows, Then the trigger, its label, the menu's title and its first entry are in the page's language
    const html = unescape(h.html());
    assert.ok(html.includes(`aria-label="${h.t.ecosystem.projectPicker}"`), `${lang}: trigger label`);
    assert.equal(html.split(`>${h.t.common.allProjects}<`).length - 1, 2, `${lang}: trigger and menu entry`);
    assert.ok(html.includes(`>${h.t.ecosystem.projectPicker}<`), `${lang}: menu title`);
    // And the English page carries no Chinese
    if (lang === 'en') assert.doesNotMatch(html, /[\u4e00-\u9fff]/);
  }
  // And with no project there is nothing to pick, said in English too
  const none = pageHarness({ entry: 'components/ecosystem/EcosystemProjectFilter.tsx', exportName: 'EcosystemProjectFilter', lang: 'en',
    mocks, answer: (key) => (key[0] === 'projects' ? { data: { data: [] } } : {}) });
  assert.ok(unescape(none.html()).includes(`>${none.t.projects.noProjects}<`));
});

test('ecosystem repo: one request by id, the deep archive shown, scan history read when opened', async () => {
  // Given the service's answer for a repository with a review, its values changed to an advice, a homepage and a failing fetch
  const recorded = answers.repo_full;
  const full = { ...recorded, relations_from: [], relations_to: [],
    profile: { ...recorded.profile, homepage: 'https://acme.dev', pushed_at: daysAgo(2), description: 'alpha does things', is_deleted: true,
      fetch_failure_count: 3, last_fetch_error: 'GitHub answered 404' },
    deep_reviews: [{ ...recorded.deep_reviews[0], integration_recommendation: 'adopt' }] };
  const answer = (key) => {
    if (key[1] === 'repo-full') return { data: full };
    if (key[1] === 'scan-history') return { data: { entries: [], total: 7 } };
    return {};
  };
  const h = pageHarness({ entry: 'pages/EcosystemDetailPage.tsx', exportName: 'EcosystemDetailPage', answer, params: { repoId: 'repo-alpha' },
    path: '/ecosystem/repo-alpha', mocks: { '@/components/ecosystem/DeepReviewSection': { DeepReviewSection: () => 'deep-reviews' },
      '@/components/ecosystem/CapabilityTags': { CapabilityTags: () => 'capabilities' },
      '@/components/ecosystem/ScanHistoryTimeline': { ScanHistoryTimeline: () => 'scan-history' } } });
  const t = h.t.ecosystem;
  const html = unescape(h.html());
  // Then the record is read once by id, never through the list
  const asked = h.queries.filter((q) => q.enabled !== false);
  assert.deepEqual(asked.map((q) => q.queryKey), [['ecosystem', 'repo-full', 'repo-alpha']]);
  await asked[0].queryFn();
  assert.equal(h.calls.at(-1).path, '/api/ecosystem/profiles/repo-alpha/full');
  for (const text of ['owner/alpha', '5,000', t.stages.architecture_done, t.repoDeleted,
    t.advice(t.recommendations.adopt), 'https://github.com/owner/alpha', 'https://acme.dev', t.homepage, t.fetchFailed, t.retry,
    t.owner, 'owner', t.language, t.lastCommit, t.lastPush, t.lastScan, t.firstSeen, t.topics, 'skills', t.description,
    'alpha does things', 'What alpha is for, at length.', t.deepArchive, 'capabilities', 'deep-reviews', 'href="/ecosystem"']) {
    assert.ok(html.includes(text), text);
  }
  assert.ok(!html.includes('scan-history'));
  assert.ok(!html.includes(t.review(t.stages.architecture_done)), 'the stage is said once');
  // When the history tab opens, Then its record is read and shown, and the address keeps the tab
  control(h.render(), t.tabHistory, { exact: false }).props.onClick();
  assert.equal(h.search().get('tab'), 'history');
  assert.ok(h.html().includes('scan-history'));
  assert.deepEqual(h.queries.at(-1).queryKey, ['ecosystem', 'scan-history', 'repo-alpha', 50]);
});

test('ecosystem repo: a related repository links to its own page, either way the relation points', () => {
  // Given the service's answer for a repository that depends on one and is forked by another
  const answer = (key) => (key[1] === 'repo-full' ? { data: answers.repo_full } : {});
  const h = pageHarness({ entry: 'pages/EcosystemDetailPage.tsx', exportName: 'EcosystemDetailPage', answer, params: { repoId: 'repo-alpha' },
    path: '/ecosystem/repo-alpha', mocks: { '@/components/ecosystem/DeepReviewSection': { DeepReviewSection: () => 'deep-reviews' },
      '@/components/ecosystem/CapabilityTags': { CapabilityTags: () => 'capabilities' } } });
  const html = unescape(h.html());
  // Then each names the other repository and opens its page, with how it relates and how sure
  const relations = h.t.ecosystem.relations;
  for (const text of ['href="/ecosystem/repo-beta"', '>owner/beta<', 'href="https://github.com/owner/beta"', relations.depends_on, '80%',
    'href="/ecosystem/repo-gamma"', '>owner/gamma<', relations.forks, '100%']) {
    assert.ok(html.includes(text), text);
  }
  assert.ok(!html.includes('undefined'));
});

/** The client's HTTP failure as the page reads it: the status and the service's message. */
class HttpError extends Error { constructor(status, message) { super(message); this.status = status; } }

test('ecosystem repo: a repository that is not there says so, another failure says why', () => {
  for (const [status, message, expected] of [[404, 'ecosystem repo not found', 'notFound'], [500, 'database is locked', 'failed']]) {
    const answer = (key) => (key[1] === 'repo-full' ? { error: new HttpError(status, message) } : {});
    const h = pageHarness({ entry: 'pages/EcosystemDetailPage.tsx', exportName: 'EcosystemDetailPage', answer, params: { repoId: 'gone' },
      mocks: { '@/api/client': { ApiHttpError: HttpError, apiFetch: async () => ({}) } } });
    const html = h.html();
    assert.ok(html.includes(expected === 'notFound' ? h.t.ecosystem.notFound : h.t.common.loadFailed(message)), expected);
  }
});

/** A batch as the service answers it, with the given id, status and other values. */
const batch = (id, status, extra = {}) => ({ ...answers.batches.batches[0], id, status, ...extra });

/** The batches page against `page(offset)`, the service's answer for that page; writes answer with `api`. */
function batchesPage(page, api = async () => ({})) {
  const answer = (key) => (key[1] === 'shallow-batches' ? { data: page(key[3]) } : {});
  return pageHarness({ entry: 'pages/EcosystemBatchesPage.tsx', exportName: 'EcosystemBatchesPage', answer, path: '/ecosystem/batches', api });
}

test('ecosystem batches: create, approve and cancel say how they went', async () => {
  // Given the service's batches: one waiting for approval, one running, two done, one cancelled
  const writes = [];
  let refuse = false;
  const h = batchesPage(() => answers.batches, async (path, options) => {
      writes.push([path, options?.body ? JSON.parse(options.body) : undefined]);
      if (refuse) throw new Error('batch status is running');
      if (path.endsWith('/approve')) return { success: true, dr_created: 28, skipped_count: 2, message: '派遣指令见 intents' };
      if (path.endsWith('/cancel')) return { success: true, message: 'ok' };
      return { success: true, candidates_count: 30, message: 'created' };
    });
  const t = h.t.ecosystem;
  const html = unescape(h.html());
  // Then each row names when, who, how many and why, in words; its id only on hover
  for (const text of [t.batchStatus.pending_approval, t.batchStatus.running, t.batchStatus.completed, t.batchStatus.cancelled,
    t.triggeredBy.user, t.candidates(30), 'weekly look', 'title="batch-0"', 'href="/ecosystem/batches/batch-0"', t.create, t.refresh]) {
    assert.ok(html.includes(text), text);
  }
  assert.match(html, new RegExp(`<dd class="num warn">1</dd><dt[^>]*>${t.batchStatus.pending_approval}</dt>`));
  // When approved, Then the page says how many went and that a session has to claim them, in its own words
  control(h.render(), t.approve).props.onClick();
  await h.settle();
  assert.equal(writes.at(-1)[0], '/api/ecosystem/shallow_batches/batch-0/approve');
  let after = h.html();
  assert.ok(after.includes(t.approved(28, 2)) && !after.includes('intents'));
  // When a cancel is refused, Then the reason stays beside the buttons
  refuse = true;
  all(h.render(), (node) => node.type === 'button' && textOf(node) === t.cancel)[0].props.onClick();
  await h.settle();
  assert.match(writes.at(-1)[0], /batch-1\/cancel$/);
  assert.ok(h.html().includes(t.cancelFailed('batch status is running')));
  // When creating is refused, Then the reason shows; when it goes through, the page says how many candidates
  control(h.render(), t.create).props.onClick();
  await h.settle();
  assert.ok(h.html().includes(t.createFailed('batch status is running')));
  refuse = false;
  control(h.render(), t.create).props.onClick();
  await h.settle();
  assert.deepEqual(writes.at(-1), ['/api/ecosystem/shallow_batches', { triggered_by: 'user', trigger_reason: t.createReason }]);
  after = h.html();
  assert.ok(after.includes(t.created(30)) && !after.includes(t.createFailed('batch status is running')));
});

test('ecosystem batches: the figures count every batch, the list goes a page at a time', async () => {
  // Given 120 batches, the service's first page of them and its counts of all of them
  const counts = { pending_approval: 4, running: 1, completed: 100, cancelled: 15 };
  const h = batchesPage((offset) => ({ ...answers.batches, total: 120, status_counts: counts, offset }));
  const t = h.t.ecosystem;
  const html = unescape(h.html());
  // Then the title and the figures count all 120, not the five rows on the page
  assert.match(html, />120<\/i><\/h2>/);
  for (const [status, value] of [['pending_approval', 4], ['running', 1], ['completed', 100]]) {
    assert.match(html, new RegExp(`<dd class="num[^"]*">${value}</dd><dt[^>]*>${t.batchStatus[status]}</dt>`), status);
  }
  // And the page says which of them it lists, and goes to the next
  assert.ok(html.includes(t.range(1, 50, 120)) && html.includes(t.pageOf(1, 3)));
  control(h.render(), h.t.common.next).props.onClick();
  const asked = h.html() && h.queries.filter((q) => q.queryKey[1] === 'shallow-batches').at(-1);
  assert.deepEqual(asked.queryKey, ['ecosystem', 'shallow-batches', 50, 50]);
  await asked.queryFn();
  assert.equal(h.calls.at(-1).path, '/api/ecosystem/shallow_batches?limit=50&offset=50');
  assert.ok(h.html().includes(t.range(51, 100, 120)));
  // When the service is one from before the counts, Then the figures are dashes, never a count of the page
  const { status_counts: _gone, ...older } = answers.batches;
  const old = batchesPage(() => older);
  assert.match(unescape(old.html()), new RegExp(`<dd class="num[^"]*">—</dd><dt[^>]*>${t.batchStatus.pending_approval}</dt>`));
});

test('ecosystem batch: facts, candidates folded past twenty, stages in words, no dead link', () => {
  // Given a running batch of 25 candidates, 10 of them scanned
  const items = Array.from({ length: 25 }, (_, n) => ({ repo_id: `r${n}`, repo_full_name: `acme/repo-${n}`, stars: 100 + n,
    stage_status: n < 10 ? 'shallow_done' : 'queued', shallow_summary_excerpt: n === 0 ? 'first summary' : '', last_commit_at: null }));
  const answer = (key) => {
    if (key[1] === 'shallow-batch') return { data: { batch: batch('b2bbbbbb-2', 'running', { approved_at: daysAgo(1), failed_count: 1 }) } };
    if (key[1] === 'shallow-batch-items') return { data: { batch_id: 'b2', items, total: 25 } };
    return {};
  };
  const h = pageHarness({ entry: 'pages/EcosystemBatchDetailPage.tsx', exportName: 'EcosystemBatchDetailPage', answer,
    params: { batchId: 'b2bbbbbb-2' }, path: '/ecosystem/batches/b2bbbbbb-2' });
  const t = h.t.ecosystem;
  let html = unescape(h.html());
  // Then the progress is counted from the candidates, the facts kept, the id on hover, no link to a page that is not there
  for (const text of [t.progress(10, 25), t.batchStatus.running, t.trigger, t.triggeredBy.user, t.candidateCount, t.createdAt, t.approvedAt,
    t.completedAt, t.newRepos, t.updatedRepos, t.metadataChanged, t.failedRepos, t.reason, 'weekly look', 'title="b2bbbbbb-2"', t.cancel,
    t.stages.shallow_done, t.stages.queued, 'href="/ecosystem/r0"', 'href="https://github.com/acme/repo-0"', 'first summary',
    t.moreCandidates(5), 'href="/ecosystem/batches"']) {
    assert.ok(html.includes(text), text);
  }
  assert.ok(!html.includes('shallow-queue') && !html.includes('acme/repo-24'));
  // When the rest is unfolded, Then every candidate shows
  all(h.render(), (node) => node.props?.['aria-expanded'] === false)[0].props.onClick();
  html = h.html();
  assert.ok(html.includes('acme/repo-24'));
});

test('ecosystem research: the candidates are the ones a batch would send, the picked ones are sent', async () => {
  // Given the service's candidates for two tags and its tags; the list would also hold repositories worded like them
  let refuse = false;
  const writes = [];
  const answer = (key) => {
    if (key[1] === 'candidates') return { data: answers.candidates };
    if (key[1] === 'tags') return { data: answers.tags };
    if (key[1] === 'profiles') return { data: answers.list };
    return {};
  };
  const sent = { repo_id: 'repo-zeta', repo_full_name: 'owner/zeta', deep_review_id: 'review-1', prompt: 'p', timeout_seconds: 1800, project_id: null };
  const h = pageHarness({ entry: 'pages/EcosystemResearchPage.tsx', exportName: 'EcosystemResearchPage', answer, path: '/ecosystem/research',
    api: async (path, options) => {
      if (!options?.method || options.method === 'GET') return {};
      writes.push([path, JSON.parse(options.body)]);
      if (refuse) throw new Error('no candidates');
      return { success: true, dispatched: 1, intents: [sent] };
    } });
  const t = h.t.ecosystem;
  // Then before a tag nothing is asked for, the existing tags are offered
  let html = unescape(h.html());
  assert.ok(html.includes(t.startWithTag));
  assert.ok(html.includes('<option value="memory_system">') && html.includes('<option value="mcp">'));
  assert.deepEqual(h.queries.filter((q) => q.enabled !== false && ['candidates', 'profiles'].includes(q.queryKey[1])), []);
  // When the two tags are added
  const input = () => all(h.render(), (node) => node.props?.id === 'tag-input')[0];
  for (const tag of ['memory_system', 'mcp']) {
    input().props.onChange({ target: { value: tag } });
    input().props.onKeyDown({ key: 'Enter', preventDefault() {} });
  }
  // Then the page lists the service's candidates, asked by those tags and the stars floor, and nothing of its own
  html = unescape(h.html());
  const asked = h.queries.filter((q) => q.queryKey[1] === 'candidates').at(-1);
  await asked.queryFn();
  assert.equal(h.calls.at(-1).path, '/api/ecosystem/lifecycle/candidates?tags=memory_system&tags=mcp&min_stars=1000&limit=50');
  for (const text of [t.goal, t.tags, t.minStars, t.removeTag('mcp'), 'owner/zeta', 'zeta in one line', t.dispatch(0)]) {
    assert.ok(html.includes(text), text);
  }
  assert.ok(!html.includes('owner/alpha'), 'tagged and worded alike, but reviewed: the service does not offer it');
  assert.deepEqual(h.queries.filter((q) => q.queryKey[1] === 'profiles'), [], 'the list is not asked');
  // When it is picked and the service refuses, Then the reason shows
  all(h.render(), (node) => node.props?.['aria-label'] === t.pick('owner/zeta'))[0].props.onChange();
  refuse = true;
  control(h.render(), t.dispatch(1)).props.onClick();
  await h.settle();
  assert.ok(h.html().includes(t.dispatchFailed('no candidates')));
  // When it goes through, Then the picked repository is what was asked for, and the page names what went
  refuse = false;
  control(h.render(), t.dispatch(1)).props.onClick();
  await h.settle();
  assert.deepEqual(writes.at(-1), ['/api/ecosystem/lifecycle/request_batch',
    { tags: ['memory_system', 'mcp'], min_stars: 1000, limit: 1, research_goal: '', repo_ids: ['repo-zeta'] }]);
  html = unescape(h.html());
  assert.ok(html.includes(t.dispatched(1, 'owner/zeta')));
  assert.ok(!/intent|Leader|Agent 工具|Stage 1/.test(html));
});

test('no page of this batch shows words for an agent', () => {
  // Given the copy of every page of this batch, both languages
  for (const lang of ['zh', 'en']) {
    const h = pageHarness({ lang });
    for (const section of ['analytics', 'prompts', 'assets', 'briefings', 'ecosystem']) {
      const words = JSON.stringify(Object.values(h.t[section]).map((value) => (typeof value === 'function' ? value('x', 1, 2) : value)));
      // Then none names a tool, an internal field, a stage number or an agent-only instruction
      assert.doesNotMatch(words, /mcp__|asset_scan_resolve|deep_review|dispatch intent|intents|Stage [0-9]|下次 tick|Agent 工具|Leader 需/, `${lang}.${section}`);
      assert.doesNotMatch(words, /—/, `${lang}.${section} has no em dash`);
    }
  }
});

test('the desk styles have no rules nothing uses', () => {
  // Given the desk's two style sheets   When each d- class they style is looked for in the sources
  // Then every one is written somewhere (a class only a removed part used goes with it)
  const code = sources().join('\n');
  for (const sheet of ['components/desk/desk.css', 'components/desk/pages.css']) {
    const names = new Set([...readFileSync(join(SRC, sheet), 'utf8').matchAll(/\.(d-[a-z0-9-]+)/g)].map(([, name]) => name));
    const unused = [...names].filter((name) => !new RegExp(`(^|[^a-z0-9-])${name}($|[^a-z0-9-])`).test(code));
    assert.deepEqual(unused, [], sheet);
  }
});
