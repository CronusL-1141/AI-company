// The reports and the settings, as the user meets them: what the first screen answers, that every
// item and action the pages had is still on them (folded or moved, never dropped), that nothing
// stands for a setting it does not keep, and that every write ends visibly, in success and in refusal.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { React, all, control, event, pageHarness, textOf } from './page-harness.mjs';

const h = React.createElement;
/** What a page shows as text: no markup and no attributes. */
const ENTITIES = { '&amp;': '&', '&lt;': '<', '&gt;': '>', '&quot;': '"', '&#x27;': "'" };
const shownText = (html) => html.replace(/<[^>]*>/g, ' ').replace(/&(?:amp|lt|gt|quot|#x27);/g, (entity) => ENTITIES[entity]).replace(/\s+/g, ' ');
const today = new Date();
const dayAgo = (days) => {
  const at = new Date(today.getFullYear(), today.getMonth(), today.getDate() - days);
  return `${at.getFullYear()}-${String(at.getMonth() + 1).padStart(2, '0')}-${String(at.getDate()).padStart(2, '0')}`;
};

// ---------------------------------------------------------------- reports

const report = (id, extra = {}) => ({ id, filename: `builder_${id}.md`, author: 'builder', topic: `topic-${id}`,
  title: `Heading of ${id}`, report_type: 'analysis', date: dayAgo(0), size_bytes: 2048, ...extra });
const project = { id: 'p1', name: 'Alpha' };

/** The reports page; `listed` answers the list (cut at its limit), `found` a topic search (rows, or word -> answer), `detail` an opened report. */
function reportsPage({ search = '', listed = [], found = [], detail, phone = false, failed = null } = {}) {
  return pageHarness({
    entry: 'pages/ReportsPage.tsx', exportName: 'ReportsPage', path: '/reports', search, phone,
    answer: ([key, a, topic, limit]) => {
      if (key === 'projects') return { data: { data: [project], total: 1 } };
      if (key === 'reports' && a === 'detail') return { data: detail };
      if (key === 'reports' && failed) return { error: failed };
      // `found` is the rows a search answers, or what the service does for each word.
      if (key === 'reports' && topic) return typeof found === 'function' ? found(topic) : { data: found.slice(0, limit) };
      if (key === 'reports') return { data: listed.slice(0, limit) };
      return {};
    },
    mocks: {
      // ESM-only on the page; what it renders is the report as written.
      'react-markdown': { __esModule: true, default: ({ children }) => h('div', { 'data-markdown': true }, children) },
      'remark-gfm': { __esModule: true, default: {} },
    },
  });
}
const rowsOf = (tree) => all(tree, (node) => node.props?.['data-report-row'] !== undefined);
const listQuery = (page) => page.queries.filter(({ queryKey: [key, a, topic], enabled }) => key === 'reports' && a !== 'detail' && !topic && enabled !== false).at(-1);

test('the reports open on the newest, a row each by its heading, under its day, with who wrote it and its kind', () => {
  const page = reportsPage({ listed: [report('a'), report('b', { title: '', topic: 'plain-topic', report_type: 'research', author: 'researcher' }),
    report('c', { date: dayAgo(1) }), report('d', { date: '2026-01-02', report_type: 'unknown-kind' })] });
  const tree = page.render();
  const rows = rowsOf(tree).map(textOf);
  assert.deepEqual(rows, ['Heading of abuilder分析', 'plain-topicresearcher研究', 'Heading of cbuilder分析', 'Heading of dbuilderunknown-kind']);
  // A row named by its heading keeps its topic on hover; one without a heading is named by its topic.
  assert.equal(rowsOf(tree)[0].props.title, 'topic-a');
  assert.equal(rowsOf(tree)[1].props.title, undefined);
  const days = all(tree, (node) => node.type === 'h3').map(textOf);
  assert.deepEqual(days, [`${page.t.reports.today} 2`, `${page.t.reports.yesterday} 1`, '2026-01-02 1']);
  assert.ok(textOf(tree).includes(page.t.reports.count(4)));
  // The first read asks for one more than it shows, which tells whether there are more.
  assert.equal(listQuery(page).queryKey[3], 51);
  assert.ok(!page.queries.some(({ queryKey, enabled }) => queryKey[2] && enabled !== false), 'no search until one is typed');
});

test('opening a report reads it beside the list and keeps it in the address; back returns to the list', () => {
  const listed = [report('a'), report('b')];
  const page = reportsPage({ listed });
  rowsOf(page.render())[1].props.onClick();
  assert.equal(page.navigations.at(-1), '?report=b');
  const opened = reportsPage({ listed, search: 'report=b', detail: { ...report('b'), content: '# Heading of b\n\nBody text' } });
  const tree = opened.render();
  const reader = all(tree, (node) => node.type === 'article')[0];
  assert.ok(reader, 'the report is read on the page');
  assert.ok(textOf(reader).includes('Body text'));
  // Its heading is the one it opens with, once; its topic, size and author are in the line above it.
  assert.equal(all(reader, (node) => node.type === 'h2').length, 0);
  for (const fact of ['builder', 'topic-b', '2.0 KB']) assert.ok(textOf(reader).includes(fact), fact);
  assert.equal(rowsOf(tree).find((row) => row.props['aria-pressed']).props.title, 'topic-b');
  control(tree, opened.t.reports.backToList).props.onClick();
  assert.equal(opened.navigations.at(-1), '?');
  // On a phone the report takes the screen; the list comes back with the way back.
  const phone = reportsPage({ listed, search: 'report=b', phone: true, detail: { ...report('b'), content: 'Body text' } });
  assert.equal(rowsOf(phone.render()).length, 0);
  assert.ok(all(phone.render(), (node) => node.type === 'article').length === 1);
});

test('typing narrows the list at once; once typing rests the service is asked by topic, so older reports are found', (context) => {
  context.mock.timers.enable({ apis: ['setTimeout'] });
  const listed = [report('alpha-1', { title: 'Alpha work' }), report('beta-1', { title: 'Beta work' })];
  const older = report('beta-0', { title: 'Old beta', date: '2026-01-02' });
  const page = reportsPage({ listed, found: [older] });
  const input = all(page.render(), (node) => node.type === 'input' && node.props.type === 'search')[0];
  input.props.onChange(event('beta'));
  assert.deepEqual(rowsOf(page.render()).map(textOf), ['Beta workbuilder分析']);
  context.mock.timers.tick(249);
  assert.ok(!page.queries.some(({ queryKey, enabled }) => queryKey[2] === 'beta' && enabled !== false));
  context.mock.timers.tick(1);
  const rows = rowsOf(page.render()).map(textOf);
  assert.deepEqual(rows, ['Beta workbuilder分析', 'Old betabuilder分析']);
  assert.ok(page.queries.some(({ queryKey, enabled }) => queryKey[2] === 'beta' && enabled !== false));
});

test('the author and the project narrow the list; the project is in the address and starts the list over', () => {
  const page = reportsPage({ listed: [report('a'), report('b', { author: 'researcher' })] });
  const [projects, authors] = all(page.render(), (node) => node.props?.['data-select'] !== undefined);
  authors.props.onValueChange('researcher');
  assert.deepEqual(rowsOf(page.render()).map(textOf), ['Heading of bresearcher分析']);
  projects.props.onValueChange('p1');
  assert.equal(page.navigations.at(-1), '?project=p1');
  const scoped = reportsPage({ search: 'project=p1', listed: [report('a')] });
  scoped.render();
  assert.equal(listQuery(scoped).queryKey[1], 'p1');
});

test('older reports come a page at a time up to the most the service lists, then the search finds the rest', () => {
  const many = Array.from({ length: 260 }, (_, index) => report(`r${index}`));
  const page = reportsPage({ listed: many });
  assert.equal(rowsOf(page.render()).length, 50);
  for (const [shown, asked] of [[100, 101], [150, 151], [200, 200]]) {
    control(page.render(), page.t.reports.earlier).props.onClick();
    const tree = page.render();
    assert.equal(rowsOf(tree).length, shown);
    assert.equal(listQuery(page).queryKey[3], asked);
  }
  const tree = page.render();
  assert.ok(!all(tree, (node) => node.type === 'button').some((node) => textOf(node) === page.t.reports.earlier));
  assert.ok(textOf(tree).includes(page.t.reports.searchForOlder));
});

test('no reports and a failed read are told apart', () => {
  const empty = reportsPage();
  assert.ok(shownText(empty.html()).includes(empty.t.reports.noReports));
  const failed = reportsPage({ failed: new Error('service down') });
  const html = failed.html();
  assert.match(html, /role="alert"[^>]*>[^<]*service down/);
  assert.ok(!shownText(html).includes(failed.t.reports.noReports));
});

test('the search of older reports says while it asks and when it fails, and what an earlier word found never shows', (context) => {
  context.mock.timers.enable({ apis: ['setTimeout'] });
  const answers = {
    beta: { data: [report('beta-0', { title: 'Old beta', date: '2026-01-02' })] },
    gamma: { error: new Error('search is down') },
    delta: { data: [] },
  };
  const page = reportsPage({ listed: [report('alpha-1', { title: 'Alpha work' })], found: (word) => answers[word] });
  const r = page.t.reports;
  const type = (word) => all(page.render(), (node) => node.type === 'input' && node.props.type === 'search')[0]
    .props.onChange(event(word));
  const said = () => shownText(page.html());

  type('beta');
  assert.ok(said().includes(r.searchingOlder) && !said().includes(r.noMatch) && !said().includes(r.noReports));
  context.mock.timers.tick(250);
  assert.deepEqual(rowsOf(page.render()).map(textOf), ['Old betabuilder分析']);
  assert.ok(!said().includes(r.searchingOlder));

  // A new word: until it rests, the last word's finds are not shown as its own.
  type('gamma');
  assert.deepEqual(rowsOf(page.render()).map(textOf), []);
  assert.ok(said().includes(r.searchingOlder) && !said().includes(r.noMatch));
  context.mock.timers.tick(250);
  const failed = page.html();
  assert.match(failed, /role="alert"[^>]*>[^<]*search is down/);
  assert.ok(!shownText(failed).includes(r.noMatch) && !shownText(failed).includes(r.noReports) && !shownText(failed).includes(r.searchingOlder));

  // Answered with nothing: said as no match, not as no reports.
  type('delta');
  context.mock.timers.tick(250);
  assert.ok(said().includes(r.noMatch) && !said().includes(r.noReports));
});

// ---------------------------------------------------------------- settings

const fullHealth = { status: 'ok', version: '9.9.9', pid: 41, db_path: '/data/aiteam.db', data_dir: '/data',
  cc_config_dir: '/home/me/.claude', provider: { kind: 'desktop', code_root: '/Applications/AI Team OS.app', python: '/py' } };
const host = { enabled: false, available: true, unavailable_reason: '', live: true, attempts_24h: 0, stages_24h: {}, reasons_24h: {}, health: 'idle' };
const wake = { hosts: { 'claude-code': host, codex: host }, changes: [], window_hours: 24 };
const launch = { agent_enabled: false, available: true, reason: '', methods: { orca: '', terminal: '', manual: '' },
  counts_24h: {}, window_hours: 24 };

/** The settings page against what the service says of itself; `api` answers writes. */
function settingsPage({ health = fullHealth, healthError = null, api, lang = 'zh' } = {}) {
  return pageHarness({
    entry: 'pages/SettingsPage.tsx', exportName: 'SettingsPage', path: '/settings', lang, api,
    answer: ([key, sub], query) => {
      if (key === 'health') return healthError ? { error: healthError } : { data: health };
      if (key === 'settings' && sub === 'wake-push') return { data: wake };
      if (key === 'settings' && sub === 'session-launch') return { data: launch };
      if (key === 'models' && sub === 'default') return { data: { success: true, data: { model: 'opus' } } };
      if (key === 'models') return { data: { success: true, data: [{ model: 'claude-x-1', alias: false, file_count: 3, last_seen_ts: 1765000000 }] } };
      if (key === 'system' && sub === 'team-templates') return query.enabled === false ? {} : { data: [{ id: 't', name: 'Review crew', description: 'Reads diffs', members: [{}, {}] }] };
      return {};
    },
    mocks: { '@/components/settings/DesktopSettingsCard': { DesktopSettingsCard: () => h('section', { 'data-desktop-settings': true }) } },
  });
}

test('settings keep every setting that saves, most used first, and nothing that stands for one it does not keep', () => {
  for (const lang of ['zh', 'en']) {
    const page = settingsPage({ lang });
    const t = page.t.settings;
    const html = page.html();
    const text = shownText(html);
    const panels = all(page.render(), (node) => node.type === 'section' && node.props['aria-labelledby']).map((node) => node.props['aria-labelledby']);
    assert.deepEqual(panels.slice(0, 4), ['settings-look', 'wake-push-title', 'session-launch-title', 'settings-model'], lang);
    for (const item of [t.interfaceLang, t.appearance, page.t.wakePush.hostTitle['claude-code'], page.t.sessionLaunch.agentEnabled,
      page.t.sessionLaunch.lastDay, t.defaultModel, t.restoreCcDefault, t.templatesTitle, t.aboutTitle]) {
      assert.ok(text.includes(item), `${lang}: ${item}`);
    }
    assert.ok(html.includes('data-desktop-settings'), 'the desktop settings stay');
    // Folded, still on the page: the models seen, what wakes a session, how launching works, the stack and license.
    for (const folded of [t.modelsSeen(1), 'claude-x-1', t.modelScope, page.t.wakePush.howItWorks, t.howItWorks, t.stackTitle, 'MIT License', 'github.com/CronusL-1141/AI-company']) {
      assert.ok(text.includes(folded), `${lang}: ${folded}`);
    }
    // No example values, no save button that saves nothing, no notice that values are made up.
    assert.doesNotMatch(text, /演示|Demo|PostgreSQL|Redis|8000|5174|SQLite \/ PostgreSQL/);
    assert.equal(all(page.render(), (node) => node.type === 'input' && node.props.type !== 'checkbox' && node.props.type !== 'search').length, 0);
    assert.ok(!html.includes('anthropics/ai-team-os'));
  }
});

test('what is running is read from the service itself, and what it does not say reads as not available', () => {
  const page = settingsPage();
  const t = page.t.settings;
  const facts = all(page.render(), (node) => node.props?.['data-testid'] === 'service-facts')[0];
  const rows = all(facts, (node) => node.type === 'div').map((row) => textOf(row));
  assert.deepEqual(rows.slice(1), [
    `${t.serviceAddress}${t.unreadable}`, `${t.database}/data/aiteam.db`, `${t.dataDir}/data`,
    `${t.claudeConfigDir}/home/me/.claude`, `${t.runningFrom}${t.sourceKinds.desktop} · /Applications/AI Team OS.app`,
  ]);
  assert.equal(rows[0], `${t.version}v9.9.9`);
  const older = settingsPage({ health: { status: 'ok', version: '1.0.0' } });
  const said = all(older.render(), (node) => node.props?.['data-testid'] === 'service-facts')[0];
  assert.equal(all(said, (node) => node.props?.className === 'nil').length, 5, 'address, database, data, config and source');
  const failed = settingsPage({ healthError: new Error('health unavailable') });
  const html = failed.html();
  assert.match(html, /role="alert"[^>]*>[^<]*health unavailable/);
  assert.equal(all(failed.render(), (node) => node.props?.className === 'nil').length, 6);
});

test('the team templates are read only once their fold is opened', () => {
  const page = settingsPage();
  const templates = () => page.queries.filter(({ queryKey }) => queryKey[1] === 'team-templates').at(-1);
  page.render();
  assert.equal(templates().enabled, false);
  control(page.render(), `${page.t.settings.templatesTitle}`, { exact: false }).props.onClick();
  const text = shownText(page.html());
  assert.notEqual(templates().enabled, false);
  assert.ok(text.includes('Review crew') && text.includes(page.t.settings.membersUnit(2)) && text.includes('Reads diffs'));
});

test('saving the default model says so, and a refused save says why and keeps the model shown', async () => {
  for (const refuse of [false, true]) {
    const page = settingsPage({ api: async (path, options) => {
      if (path === '/api/models/default' && options?.method === 'PUT' && refuse) throw new Error('settings.json is busy');
      return { success: true, data: { ok: true } };
    } });
    control(page.render(), page.t.settings.restoreCcDefault).props.onClick();
    await page.settle();
    assert.deepEqual(page.calls.at(-1), { path: '/api/models/default', method: 'PUT', body: { model: '' } });
    const html = page.html();
    if (refuse) {
      assert.match(html, new RegExp(`role="alert"[^>]*>${page.t.settings.modelSaveFailed('settings.json is busy')}<`));
      assert.ok(!html.includes(page.t.settings.modelSavedHint));
    } else {
      assert.match(html, new RegExp(`role="status"[^>]*>${page.t.settings.modelSavedHint}<`));
    }
  }
});

test('the session launch switch saves on its own and a refusal is said beside it', async () => {
  for (const refuse of [false, true]) {
    const page = settingsPage({ api: async (path, options) => {
      if (refuse && options?.method === 'PUT') throw new Error('not on this machine');
      return { ...launch, agent_enabled: true };
    } });
    const toggle = all(page.render(), (node) => node.props?.['aria-labelledby'] === 'session-launch-agent-label')[0];
    toggle.props.onCheckedChange(true);
    await page.settle();
    const write = page.calls.find((call) => call.method === 'PUT');
    assert.equal(write?.path, '/api/settings/session-launch');
    assert.deepEqual(write.body, { agent_enabled: true });
    assert.equal(/role="alert"[^>]*>[^<]*/.test(page.html().slice(page.html().indexOf('session-launch-title'))), refuse);
  }
});
