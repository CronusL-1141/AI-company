// The pages behind "more", second half: analytics, pending, prompts, the ecosystem and its pages,
// the workflow assets, and three small things (the plan page's price line, the imported computers'
// project picker, the desk's unused styles). Each page keeps every fact and action it had; writes
// say how they went; nothing on them is worded for an agent.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync, statSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { all, control, pageHarness, textOf } from './page-harness.mjs';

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
const efficiency = { task_completion: { total_tasks: 30, completed_tasks: 12, completion_rate: 0.4, avg_completion_hours: 2.5 },
  avg_tools_per_task: 7.5, agent_utilization: [],
  top_agents: [{ agent_id: 'a1b2c3d4-0000-4000-8000-000000000001', agent_name: 'builder', activity_count: 50, tools_used: 4,
    span_hours: 2, activities_per_hour: 25, first_active: null, last_active: null }] };

function analytics() {
  const answer = (key) => {
    if (key[0] === 'projects') return { data: { data: [] } };
    if (key[1] === 'tool-usage') return { data: tools };
    if (key[1] === 'agent-productivity') return { data: { success: true, total: 1, total_activities: 9, limit: 20, offset: 0,
      data: [{ agent_id: 'a1b2c3d4-0000-4000-8000-000000000002', agent_name: 'Codex Leader', activity_count: 9, tools_used: 3,
        last_active: '2026-10-13T10:00:00+00:00' }] } };
    if (key[1] === 'timeline') return { data: [{ hour: '2026-10-13T10:00:00+00:00', count: 4 }, { hour: '2026-10-13T11:00:00+00:00', count: 6 }] };
    if (key[1] === 'efficiency') return { data: efficiency };
    return {};
  };
  return pageHarness({ entry: 'pages/AnalyticsPage.tsx', exportName: 'AnalyticsPage', answer, path: '/analytics' });
}

test('analytics: one block of figures, the day, the tools and the agents, the long tool list folded', () => {
  // Given eleven tools, one agent, two hours of activity and the efficiency figures
  const h = analytics();
  const t = h.t.analytics;
  // When the page opens
  const html = unescape(h.html());
  // Then the six figures are one block, with what the completion rate is made of
  for (const text of [t.totalActivities, '>1,890<', t.observedAgents, t.topTool, '>Bash<', t.taskCompletionRate, '>40%<',
    t.completedOf(12, 30), t.avgCompletionTime, t.timeHours(2.5), t.avgToolsPerTask, '>7.5<']) {
    assert.ok(html.includes(text), text);
  }
  // the day, each hour on this computer's clock, its count on hover
  assert.ok(html.includes(t.dayTotal(10)));
  const local = new Date('2026-10-13T10:00:00+00:00').getHours();
  assert.ok(html.includes(`title="${t.timeTooltip(local, 4)}"`), 'hour hover');
  // the tools: eight, the rest folded with their number; an MCP tool by its own name, the full one on hover
  assert.ok(html.includes(t.toolKinds(11)) && html.includes(t.moreTools(3)));
  assert.ok(html.includes('title="mcp__ai-team-os__task_memo_add"') && html.includes('>task_memo_add<'));
  assert.ok(!html.includes('>WebSearch<'), 'folded');
  control(h.render(), t.moreTools(3)).props.onClick();
  assert.ok(unescape(h.html()).includes('>Agent<'), 'unfolded');
  // the agents, each with its activity, tools and last time; the most efficient below
  for (const text of ['Codex Leader', t.activityCount(9), t.toolKinds(3), t.topAgents, 'builder', t.activeHours(2), t.perHour(25)]) {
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
  briefings = [briefing('b1')], search = '', write = async () => ({ success: true }) } = {}) {
  const answer = (key) => {
    if (key[0] === 'notices' && key[1] === 'summary') return { data: counts };
    if (key[0] === 'notices' && key[1] === 'list') return { data: { items: notices, total: notices.length, limit: 20, offset: 0, language: 'zh' } };
    if (key[0] === 'briefings') return { data: { items: briefings, total: briefings.length } };
    if (key[0] === 'projects') return { data: { data: [{ id: 'p1', name: 'Project One', root_path: '/p1' }] } };
    if (key[0] === 'tasks' || String(key[0]).includes('waiting')) return { data: { data: [] } };
    return {};
  };
  return pageHarness({ entry: 'pages/BriefingsPage.tsx', exportName: 'BriefingsPage', answer, search, path: '/briefings',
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
const repo = (id, name, extra = {}) => ({ id, repo_full_name: name, name: name.split('/')[1], owner: name.split('/')[0],
  description: `${name} does things`, stars: 1234, language: 'Python', topics: ['mcp'], homepage: null, last_commit_at: daysAgo(3),
  needs_deep_review: false, one_line_summary: null, last_scanned_at: daysAgo(1), first_seen_at: daysAgo(90), stage_status: 'shallow_done',
  shallow_summary: `what ${name} is for`, research_count: 0, fetch_failure_count: 0, ...extra });
const failing = repo('r1', 'acme/failing', { is_deleted: true, research_count: 2, stage_status: 'shallow_failed', fetch_failure_count: 3,
  last_fetch_error: 'HTTP 404 from GitHub', topics: ['mcp', 'agent', 'memory', 'skills', 'claude', 'cli'], is_archived: true,
  last_active_status: 'archived' });
const quiet = repo('r2', 'acme/quiet', { last_commit_at: daysAgo(400), needs_deep_review: true, topics: ['agent'], last_active_status: 'active' });
const facets = { category: {}, language: {}, archived: {}, topics: { mcp: 50, agent: 30, memory: 9 },
  stage: { queued: 40, shallow_done: 70, architecture_done: 10, debated: 3, referenced: 1, integrated: 1 } };
const ecoMocks = {
  '@/components/ecosystem/EcosystemProjectFilter': { EcosystemProjectFilter: () => 'project-picker' },
  '@/context/ProjectContext': { useProject: () => ({ projectId: null, projectName: null }) },
};

/** The ecosystem list against two repositories of 125; writes answer with `write`. */
function ecosystem(write = async () => ({ success: true })) {
  const answer = (key) => {
    if (key[1] === 'profiles') return { data: { profiles: [failing, quiet], total: 125, has_more: true, facet_counts: facets } };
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
  // Given 125 repositories, of which the page holds two: one failing, deleted and researched; one archived and quiet
  let refuse = false;
  const h = ecosystem(async (path) => { if (refuse) throw new Error('rate limited'); return { success: true, repo_full_name: path, next_action: 'tick' }; });
  const t = h.t.ecosystem;
  const html = unescape(h.html());
  // Then the four figures count over every repository, the count says how many of how many are shown
  for (const [label, value] of [[t.figTotal, 125], [t.figQueued, 40], [t.figResearched, 15], [t.figArchived, 1]]) {
    assert.match(html, new RegExp(`<dd class="num[^"]*">${value}</dd><dt[^>]*>${label}</dt>`), label);
  }
  assert.ok(html.includes(t.count(2, 125)));
  assert.ok(html.includes(t.range(1, 100, 125)) && html.includes(t.pageOf(1, 2)));
  // And the latest scan in a line, the earlier one folded
  for (const text of [t.latestScan, t.scanStatus.completed, t.strategy.incremental, t.added(4), t.updated(20), t.changed(3), t.earlierScans(1)]) {
    assert.ok(html.includes(text), text);
  }
  assert.ok(!html.includes(t.strategy.full), 'the earlier scan is folded');
  // And every card fact, the project picker and the links to batches and candidates
  for (const text of ['project-picker', 'href="/ecosystem/batches"', 'href="/ecosystem/research"', 'href="/ecosystem/r1"', 'acme/failing',
    '1.2k', 'Python', t.researched(2), t.researchedHint(2), t.deleted, t.fetchFailed, t.failures(3), 'HTTP 404 from GitHub', t.retry,
    'what acme/failing is for', '+2', 'title="claude, cli"', t.daysAgo(3), t.archived, t.quiet, t.quietHint, t.needsReview, t.hotTopics]) {
    assert.ok(html.includes(text), text);
  }
  // When a top topic is pressed, Then the page narrows to it in the browser without asking again
  const before = h.queries.filter((q) => q.queryKey[1] === 'profiles').at(-1).queryKey;
  all(h.render(), (node) => node.type === 'button' && textOf(node).startsWith('agent'))[0].props.onClick();
  let after = unescape(h.html());
  assert.ok(after.includes(t.count(2, 125)), 'both carry agent');
  all(h.render(), (node) => node.type === 'button' && textOf(node).startsWith('memory'))[0].props.onClick();
  assert.deepEqual(h.queries.filter((q) => q.queryKey[1] === 'profiles').at(-1).queryKey, before);
  after = unescape(h.html());
  assert.ok(after.includes(t.count(2, 125)) && after.includes(t.topicsPicked(2)));
  // When the filters are cleared, Then the figures keep their counts
  control(h.render(), t.clearFilters).props.onClick();
  assert.deepEqual(h.queries.filter((q) => q.queryKey[1] === 'profiles').at(-1).queryKey[2], { limit: 100, facetCounts: true, offset: 0 });
  // When a retry is refused, Then the reason shows on the card; when it goes through, the page says so
  refuse = true;
  control(h.render(), t.retry).props.onClick();
  await h.settle();
  assert.ok(h.html().includes(t.retryFailed('rate limited')));
  refuse = false;
  control(h.render(), t.retry).props.onClick();
  await h.settle();
  assert.equal(h.calls.at(-1).path, '/api/ecosystem/profiles/r1/retry');
  const done = h.html();
  assert.ok(done.includes(t.retryDone) && done.includes(t.retried) && !done.includes('tick'));
});

test('ecosystem repo: one request by id, the deep archive shown, scan history read when opened', async () => {
  // Given a repository with a review, an advice, a homepage and a failing fetch
  const review = { id: 'd1', repo_id: 'r1', status: 'completed', stage_status: 'architecture_done', integration_recommendation: 'adopt',
    created_at: daysAgo(2), summary: 'how it is built' };
  const full = { profile: { ...failing, homepage: 'https://acme.dev', pushed_at: daysAgo(2) }, tags: [], deep_reviews: [review],
    relations_from: [], relations_to: [], scan_run: null };
  const answer = (key) => {
    if (key[1] === 'repo-full') return { data: full };
    if (key[1] === 'scan-history') return { data: { entries: [], total: 7 } };
    return {};
  };
  const h = pageHarness({ entry: 'pages/EcosystemDetailPage.tsx', exportName: 'EcosystemDetailPage', answer, params: { repoId: 'r1' },
    path: '/ecosystem/r1', mocks: { '@/components/ecosystem/DeepReviewSection': { DeepReviewSection: () => 'deep-reviews' },
      '@/components/ecosystem/RelationsSection': { RelationsSection: () => 'relations' },
      '@/components/ecosystem/CapabilityTags': { CapabilityTags: () => 'capabilities' },
      '@/components/ecosystem/ScanHistoryTimeline': { ScanHistoryTimeline: () => 'scan-history' } } });
  const t = h.t.ecosystem;
  const html = unescape(h.html());
  // Then the record is read once by id, never through the list
  const asked = h.queries.filter((q) => q.enabled !== false);
  assert.deepEqual(asked.map((q) => q.queryKey), [['ecosystem', 'repo-full', 'r1']]);
  await asked[0].queryFn();
  assert.equal(h.calls.at(-1).path, '/api/ecosystem/profiles/r1/full');
  for (const text of ['acme/failing', '1,234', t.stages.architecture_done, t.repoDeleted,
    t.advice(t.recommendations.adopt), 'https://github.com/acme/failing', 'https://acme.dev', t.homepage, t.fetchFailed, t.retry,
    t.owner, 'acme', t.language, t.lastCommit, t.lastPush, t.lastScan, t.firstSeen, t.topics, 'skills', t.description,
    'acme/failing does things', t.deepArchive, 'capabilities', 'deep-reviews', 'relations', 'href="/ecosystem"']) {
    assert.ok(html.includes(text), text);
  }
  assert.ok(!html.includes('scan-history'));
  assert.ok(!html.includes(t.review(t.stages.architecture_done)), 'the stage is said once');
  // When the history tab opens, Then its record is read and shown, and the address keeps the tab
  control(h.render(), t.tabHistory, { exact: false }).props.onClick();
  assert.equal(h.search().get('tab'), 'history');
  assert.ok(h.html().includes('scan-history'));
  assert.deepEqual(h.queries.at(-1).queryKey, ['ecosystem', 'scan-history', 'r1', 50]);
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

const batch = (id, status, extra = {}) => ({ id, project_id: null, triggered_by: 'user', trigger_reason: 'weekly look', candidates_count: 30,
  status, approved_by: null, approved_at: null, completed_at: null, new_repos_count: 2, updated_repos_count: 5, metadata_changed_count: 1,
  failed_count: 0, created_at: daysAgo(1), updated_at: daysAgo(1), ...extra });

test('ecosystem batches: create, approve and cancel say how they went', async () => {
  // Given a batch waiting for approval, one running and one done
  const writes = [];
  let refuse = false;
  const answer = (key) => (key[1] === 'shallow-batches'
    ? { data: { total: 3, batches: [batch('b1aaaaaa-1', 'pending_approval'), batch('b2', 'running'), batch('b3', 'completed')] } } : {});
  const h = pageHarness({ entry: 'pages/EcosystemBatchesPage.tsx', exportName: 'EcosystemBatchesPage', answer, path: '/ecosystem/batches',
    api: async (path, options) => {
      writes.push([path, options?.body ? JSON.parse(options.body) : undefined]);
      if (refuse) throw new Error('batch status is running');
      if (path.endsWith('/approve')) return { success: true, dr_created: 28, skipped_count: 2, message: '派遣指令见 intents' };
      if (path.endsWith('/cancel')) return { success: true, message: 'ok' };
      return { success: true, candidates_count: 30, message: 'created' };
    } });
  const t = h.t.ecosystem;
  const html = unescape(h.html());
  // Then each row names when, who, how many and why, in words; its id only on hover
  for (const text of [t.batchStatus.pending_approval, t.batchStatus.running, t.batchStatus.completed, t.triggeredBy.user, t.candidates(30),
    'weekly look', 'title="b1aaaaaa-1"', 'href="/ecosystem/batches/b1aaaaaa-1"', t.create, t.refresh]) {
    assert.ok(html.includes(text), text);
  }
  assert.match(html, new RegExp(`<dd class="num warn">1</dd><dt[^>]*>${t.batchStatus.pending_approval}</dt>`));
  // When approved, Then the page says how many went and that a session has to claim them, in its own words
  control(h.render(), t.approve).props.onClick();
  await h.settle();
  assert.equal(writes.at(-1)[0], '/api/ecosystem/shallow_batches/b1aaaaaa-1/approve');
  let after = h.html();
  assert.ok(after.includes(t.approved(28, 2)) && !after.includes('intents'));
  // When a cancel is refused, Then the reason stays beside the buttons
  refuse = true;
  all(h.render(), (node) => node.type === 'button' && textOf(node) === t.cancel)[1].props.onClick();
  await h.settle();
  assert.match(writes.at(-1)[0], /b2\/cancel$/);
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

test('ecosystem research: dispatching says which repositories went, a refusal says why', async () => {
  // Given two candidates for the tag "agent"
  let refuse = false;
  const writes = [];
  const answer = (key) => (key[1] === 'profiles' ? { data: { profiles: [failing, quiet], total: 2 } } : {});
  const h = pageHarness({ entry: 'pages/EcosystemResearchPage.tsx', exportName: 'EcosystemResearchPage', answer, path: '/ecosystem/research',
    api: async (path, options) => {
      writes.push([path, JSON.parse(options.body)]);
      if (refuse) throw new Error('no candidates');
      return { dispatched: 1, intents: [{ repo_full_name: 'acme/quiet' }] };
    } });
  const t = h.t.ecosystem;
  assert.ok(h.html().includes(t.startWithTag) === false, 'candidates show');
  const input = () => all(h.render(), (node) => node.props?.id === 'tag-input')[0];
  input().props.onChange({ target: { value: 'agent' } });
  input().props.onKeyDown({ key: 'Enter', preventDefault() {} });
  let html = unescape(h.html());
  for (const text of [t.goal, t.tags, t.minStars, t.removeTag('agent'), 'acme/quiet', t.stages.shallow_done, t.dispatch(0)]) {
    assert.ok(html.includes(text), text);
  }
  // When one is picked and the service refuses, Then the reason shows
  all(h.render(), (node) => node.props?.['aria-label'] === t.pick('acme/quiet'))[0].props.onChange();
  refuse = true;
  control(h.render(), t.dispatch(1)).props.onClick();
  await h.settle();
  assert.ok(h.html().includes(t.dispatchFailed('no candidates')));
  // When it goes through, Then the page names what went and says a session has to claim it, with no word for an agent
  refuse = false;
  control(h.render(), t.dispatch(1)).props.onClick();
  await h.settle();
  assert.deepEqual(writes.at(-1), ['/api/ecosystem/lifecycle/request_batch', { tags: ['agent'], min_stars: 1000, limit: 1, research_goal: '' }]);
  html = unescape(h.html());
  assert.ok(html.includes(t.dispatched(1, 'acme/quiet')));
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
