// The usage overview as rendered, in both languages. The answers follow
// aiteam.types.UsageSeries; tests/integration/test_usage_series_api.py checks the same
// fields against the real API.
import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { test } from 'node:test';

const require = createRequire(import.meta.url);
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');
const ts = require('typescript');
const SRC = fileURLToPath(new URL('../src/', import.meta.url));
const CC = 'claude-code';
const LIVE_SINCE = '2026-11-27';

function loader(mocks) {
  const cache = new Map();
  const ui = new Proxy({}, { get: (_, name) => ({ children, title, value, onClick, ...props }) =>
    React.createElement('span', { title, 'data-ui': name, 'data-value': value, 'aria-pressed': props['aria-pressed'] ?? props.render?.props['aria-pressed'] }, children) });
  const icons = new Proxy({}, { get: (_, name) => () => React.createElement('i', { 'data-icon': name }) });
  return function load(path) {
    const target = path.startsWith('@/') ? resolve(SRC, path.slice(2)) : resolve(SRC, path);
    const absolute = ['', '.ts', '.tsx', '/index.ts'].map((suffix) => target + suffix).find(existsSync);
    assert.ok(absolute, `Missing source: ${path}`);
    if (cache.has(absolute)) return cache.get(absolute).exports;
    const output = ts.transpileModule(readFileSync(absolute, 'utf8'), { compilerOptions: {
      module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX,
    } }).outputText;
    const module = { exports: {} };
    cache.set(absolute, module);
    new Function('require', 'module', 'exports', output)((name) => {
      if (name === 'lucide-react') return icons;
      const local = name.startsWith('.') ? '@/' + resolve(dirname(absolute), name).slice(SRC.length) : name;
      if (local in mocks) return mocks[local];
      if (local.startsWith('@/components/ui/')) return ui;
      return local.startsWith('@/') ? load(local) : require(name);
    }, module, module.exports);
    return module.exports;
  };
}

const languages = {};
{
  const load = loader({});
  languages.zh = load('i18n/zh.ts').zh;
  languages.en = load('i18n/en.ts').en;
}

const value = (output, extra = {}) => ({ output_tokens: output, input_tokens: output * 100,
  cache_creation_tokens: 0, cache_read_tokens: output * 1000, requests: 3, ...extra });
const MODELS = [
  { key: 'codex:alpha', label: 'alpha', harness: 'codex', color: 1, members: [] },
  { key: `${CC}:beta`, label: 'beta', harness: CC, color: 2, members: [] },
];

const DAY = 86_400_000;
const dayAt = (index) => new Date(Date.UTC(2026, 11, 16) - (364 - index) * DAY).toISOString().slice(0, 10);
const hourAt = (index) => `2026-12-${index < 18 ? 15 : 16}T${String((index + 6) % 24).padStart(2, '0')}:00:00-08:00`;

/** A year without a record, then `days`: changes to a measured, empty day, the last one today. */
function year(days = {}, changes = {}) {
  const first = 365 - Object.keys(days).length;
  return {
    metric: 'usage_sum', grain: 'day', span: 365, group_by: 'model', utc_offset_minutes: -480, groups: MODELS,
    buckets: Array.from({ length: 365 }, (_, index) => ({
      start: dayAt(index), state: 'no_record', complete: false, active: false, values: {}, unmeasured: {},
      ...(index >= first && { state: 'measured', complete: true, ...days[index - first] }),
    })),
    coverage: {
      codex: { measured_from: '2026-09-03', complete_from: '2026-09-03', backfilled_until: null },
      [CC]: { measured_from: '2026-10-22', complete_from: LIVE_SINCE, backfilled_until: LIVE_SINCE },
    },
    recorded_from: dayAt(first), last_used_at: '2026-12-15T21:45:00-08:00', generated_at: '2026-12-16T20:10:00Z',
    ...changes,
  };
}

function day(hours = {}, changes = {}) {
  return {
    ...year(), grain: 'hour', span: 24,
    buckets: Array.from({ length: 24 }, (_, index) => ({
      start: hourAt(index), state: 'measured', complete: true, active: false, values: {}, unmeasured: {}, ...hours[index],
    })),
    ...changes,
  };
}

const used = (values, changes = {}) => ({ active: true, values, ...changes });
const WEEK = [1, 2, 3, 4, 5, 6, 7].map((output) => used({ 'codex:alpha': value(output * 10) }));

/** The page module with its two answers, the machines that sync, and the machine filter. */
function page({ lang = 'zh', yearly = year(WEEK), hourly = day({ 20: used({ 'codex:alpha': value(9) }) }), nodes, node = null, error = null } = {}) {
  const t = languages[lang];
  const asked = [];
  const tips = [];
  const load = loader({
    '@/i18n': { useT: () => t, useLang: () => lang },
    '@tanstack/react-query': { useQueryClient: () => ({}) },
    '@/api/client': {},
    '@/api/sync': { useSyncNodes: () => ({ data: nodes }) },
    '@/stores/nodeFilter': { useNodeFilter: (select) => select({ node }) },
    '@/api/usageSeries': {
      ...loader({ '@tanstack/react-query': {}, '@/api/client': {} })('api/usageSeries.ts'),
      useUsageSeries: (grain, span, split, scope) => {
        asked.push({ grain, span, split, scope });
        return { data: grain === 'day' ? yearly : hourly, error, isPlaceholderData: false };
      },
    },
    '@/components/usage-overview/ChartTip': {
      useChartTip: () => ({ tip: null, bind: (content) => { tips.push(content); return {}; } }),
    },
  });
  const { UsageOverview } = load('components/usage-overview/UsageOverview.tsx');
  const render = (project) => renderToStaticMarkup(React.createElement(UsageOverview, { project, heading: null }));
  return { t, text: t.usageOverview, load, asked, tips, html: render(''), render };
}

const cell = (html, date) => html.match(new RegExp(`<rect data-day="${date}"[^>]*>`))[0];
const attribute = (tag, name) => tag.match(new RegExp(` ${name}="([^"]*)"`))?.[1];
const cellsOf = (html) => [...html.matchAll(/<rect data-day="[^>]*>/g)].map(([tag]) => tag);

test('opens on output tokens and offers messages', () => {
  for (const lang of ['zh', 'en']) {
    const { html, text, asked } = page({ lang });
    const measures = html.match(new RegExp(`role="group" aria-label="${text.measureLabel}"[^>]*>(.*?)</div>`))[1];
    assert.deepEqual([...measures.matchAll(/aria-pressed="(\w+)"[^>]*>([^<]+)</g)].map(([, on, label]) => [label, on]),
      [['Tokens', 'true'], [text.measureMessages, 'false']]);
    assert.match(html, new RegExp(`aria-pressed="true"[^>]*>${text.layerOutput}<`));
    assert.ok(html.includes(text.heatmapMeta(`${text.layerOutput} Tokens`)));
    assert.doesNotMatch(html, /\$|金额|cost/i);
    // 10 + 20 + ... + 70 output tokens; the input layer, a hundred times that, is not in it.
    assert.ok(html.includes(text.last7Meta('40', '280')), 'the week counts output tokens');
    assert.deepEqual(asked.map(({ grain, span, split }) => [grain, span, split]), [['day', 365, 'model'], ['hour', 24, 'model']]);
  }
});

test('each measure reads its own number, and the four layers are never added up', () => {
  const { load, t } = page();
  const { measuresOf } = load('components/usage-overview/measures.ts');
  const usage = value(1_500, { cache_creation_tokens: null });
  const [tokens, messages] = measuresOf(t, 'output_tokens');
  assert.equal(tokens.format(tokens.read(usage)), '1.5K');
  assert.deepEqual(tokens.details(usage).map((row) => row.value), ['1.5K', '150K', t.execution.notMeasured, '1.5M']);
  assert.equal(measuresOf(t, 'input_tokens')[0].read(usage), 150_000);
  assert.equal(messages.format(messages.read({ ...usage, requests: 182_340 })), '182,340');
});

test('the heatmap tells five kinds of day apart', () => {
  const alpha = { 'codex:alpha': value(10) };
  for (const lang of ['zh', 'en']) {
    const { html, tips, text } = page({ lang, yearly: year([
      { state: 'unmeasured', complete: false, active: true, unmeasured: { [CC]: 2 } },
      used(alpha, { state: 'partial', complete: false, unmeasured: { [CC]: 1 } }),
      {},
      used(alpha),
    ]) });
    const days = [dayAt(360), dayAt(361), dayAt(362), dayAt(363), dayAt(364)].map((date) => cell(html, date));
    assert.deepEqual(days.map((tag) => attribute(tag, 'data-state')),
      ['no_record', 'unmeasured', 'partial', 'measured', 'measured']);
    const looks = days.map((tag) => attribute(tag, 'style').replace(/#hatch-[^)]*/, '#hatch'));
    assert.equal(new Set(looks).size, 5, looks.join('\n'));
    assert.match(looks[3], /--usage-shade-0/);
    const says = (date) => tips.find(({ title }) => title === date);
    assert.deepEqual(says(dayAt(360)), { title: dayAt(360), rows: [], notes: [text.stepNoRecord] });
    assert.deepEqual(says(dayAt(361)).notes, [text.stepUnmeasured(2)]);
    assert.deepEqual(says(dayAt(361)).rows, []);
    assert.deepEqual(says(dayAt(362)).notes, [text.stepMissing('Claude Code', 1)]);
    assert.equal(says(dayAt(362)).rows[0].value, '10');
    assert.deepEqual(says(dayAt(363)).notes, [text.stepNothing]);
    assert.equal(says(dayAt(364)).rows.length, 4);
    assert.deepEqual(says(dayAt(364)).notes, []);
    assert.ok(html.includes(text.noRecordSince(dayAt(361))));
  }
});

test('a year is drawn whole: seven rows, today at the end of the last column', () => {
  const { html } = page();
  const cells = cellsOf(html);
  assert.equal(cells.length, 365);
  const rows = new Set(cells.map((tag) => attribute(tag, 'y')));
  assert.equal(rows.size, 7);
  // 16 December 2026 is a Wednesday, the fourth row of a week that starts on Sunday.
  const [last] = cells.slice(-1);
  assert.equal(attribute(last, 'data-day'), '2026-12-16');
  assert.equal([...rows].map(Number).sort((a, b) => a - b).indexOf(Number(attribute(last, 'y'))), 3);
  assert.equal(Number(attribute(last, 'x')), Math.max(...cells.map((tag) => Number(attribute(tag, 'x')))));
});

test('an unmetered day stands in the week as a stub that moves no scale', () => {
  const week = [...WEEK];
  week[2] = { state: 'unmeasured', complete: false, active: true, unmeasured: { [CC]: 4 } };
  const { html } = page({ yearly: year(week) });
  const column = html.match(new RegExp(`<g data-step="${dayAt(360)}"[^>]*>.*?</g>`))[0];
  assert.match(column, /data-known="none"/);
  assert.match(column, /url\(#hatch/);
  assert.doesNotMatch(column, /--usage-series/);
  assert.match(html, />80<\/text>/); // the largest day is 70
});

test('three empty states say three things', () => {
  const none = { groups: [], coverage: {}, recorded_from: null, last_used_at: null };
  for (const lang of ['zh', 'en']) {
    const empty = { lang, yearly: year([], none), hourly: day({}, none) };
    const fresh = page(empty);
    const { text } = fresh;
    assert.equal(fresh.html.split(text.emptyFresh).length - 1, 2, 'in place of both column charts');
    assert.ok(fresh.html.includes(text.emptyFreshHint));
    assert.equal(fresh.html.split('>—<').length - 1, 4, 'no number is made up');
    assert.ok(!fresh.html.includes(text.coverageTitle));
    assert.ok(cellsOf(fresh.html).every((tag) => attribute(tag, 'data-state') === 'no_record'));

    const project = page(empty).render('p-1');
    const says = (html, title) => html.includes(`>${title}<`);
    assert.ok(says(project, text.emptyProject) && !says(project, text.emptyFresh));
    const machine = page({ ...empty, node: 'desk' }).html;
    assert.ok(says(machine, text.emptyScope) && !says(machine, text.emptyFresh));

    const quiet = page({ lang, hourly: day() });
    assert.ok(says(quiet.html, text.emptyDay) && says(quiet.html, text.emptyDayHint('12-15 21:45')));
    assert.ok(!says(quiet.html, text.emptyFresh) && quiet.html.includes(text.last7Meta('40', '280')));
  }
});

test('a failed request shows the error and no earlier numbers', () => {
  const { html, t } = page({ error: new Error('boom') });
  assert.ok(html.includes(t.common.loadFailed('boom')));
  assert.equal(cellsOf(html).length, 0);
});

test('splits that cannot say anything are not offered', () => {
  const syncing = (...names) => ({ role: 'center', node_id: names[0], nodes: names, center_url: '' });
  const offered = (html, text) => {
    const group = html.match(new RegExp(`role="group" aria-label="${text.splitLabel}"[^>]*>(.*?)</div>`));
    return group ? [...group[1].matchAll(/>([^<]+)<\/button>/g)].map(([, label]) => label) : [];
  };
  const one = page();
  const { text } = one;
  assert.deepEqual(offered(one.html, text), [text.byModel, text.byProject]);
  assert.deepEqual(offered(one.render('p-1'), text), []);
  assert.deepEqual(offered(page({ nodes: syncing('desk') }).html, text), [text.byModel, text.byProject]);
  const two = page({ nodes: syncing('desk', 'lab') });
  assert.deepEqual(offered(two.html, text), [text.byModel, text.byProject, text.byNode]);
  assert.deepEqual(offered(two.render('p-1'), text), [text.byModel, text.byNode]);
});

test('a pressed legend entry narrows the heatmap and fades the other bars', () => {
  const yearly = year([
    used({ 'codex:alpha': value(10) }),
    used({ 'codex:alpha': value(10), [`${CC}:beta`]: value(500) }),
  ]);
  const { load, t, tips } = page({ yearly });
  const { shownGroups } = load('components/usage-overview/seriesView.ts');
  const { measuresOf } = load('components/usage-overview/measures.ts');
  const groups = shownGroups(yearly, t);
  const beta = groups[1];
  const [measure] = measuresOf(t, 'output_tokens');
  tips.length = 0;
  const { YearCard } = load('components/usage-overview/YearCard.tsx');
  const map = renderToStaticMarkup(React.createElement(YearCard, { series: yearly, measure, only: beta }));
  assert.equal(attribute(cell(map, dayAt(363)), 'data-shade'), '0');
  assert.notEqual(attribute(cell(map, dayAt(364)), 'data-shade'), '0');
  assert.ok(map.includes(t.usageOverview.onlyGroup('beta')));
  assert.deepEqual(tips.at(-2), { title: `${dayAt(363)} · beta`, rows: [], notes: [t.usageOverview.stepNothing] });
  assert.equal(tips.at(-1).rows[0].value, '500');

  const { stepColumn } = load('components/usage-overview/seriesView.ts');
  const column = stepColumn(yearly.buckets[364], groups, measure, { label: '', title: '', only: beta.key, soFar: true, t });
  assert.deepEqual(column.parts.map(({ key, faded }) => [key, faded]), [['codex:alpha', true], [beta.key, false]]);
  assert.deepEqual(column.tip.notes, [t.usageOverview.stepSoFar]);
});

test('groups without a name of their own say what they are', () => {
  const { load, t, text } = page();
  const { shownGroups } = load('components/usage-overview/seriesView.ts');
  const syncing = { role: 'center', node_id: 'desk', nodes: ['desk', 'lab'], center_url: '' };
  const named = (split, groups, nodes = syncing) => shownGroups(year([], { group_by: split,
    groups: groups.map((group) => ({ label: null, harness: null, color: null, members: [], ...group })) }), t, nodes)
    .map(({ name, fill }) => [name, fill]);
  assert.deepEqual(named('project', [{ key: 'unassigned' }, { key: '4e88824b-0000', color: 3 }, { key: 'other' }]), [
    [text.unassigned, 'var(--usage-series-unassigned)'],
    [text.deletedProject('4e88824b'), 'var(--usage-series-3)'],
    [text.other, 'var(--usage-series-other)'],
  ]);
  assert.deepEqual(named('node', [{ key: 'node:desk', label: 'desk', color: 2 }, { key: 'node:', color: 1 }]), [
    ['desk', 'var(--usage-series-2)'], [t.sync.beforeCutOver, 'var(--usage-series-1)'],
  ]);
  assert.deepEqual(named('node', [{ key: 'node:', color: 1 }], { ...syncing, role: 'standalone' }), [[t.sync.thisMachine, 'var(--usage-series-1)']]);
  const [other] = shownGroups(year([], { groups: [{ key: 'other', label: null, harness: null, color: null,
    members: [{ key: 'codex:m-9', label: 'm-9', harness: 'codex', requests: 1200 }] }] }), t);
  assert.deepEqual(other.holds, [{ label: 'm-9', value: `1,200 ${text.measureMessages}` }]);
});

test('a sum over days not fully metered says so, and which days', () => {
  const short = used({ 'codex:alpha': value(10) }, { complete: false });
  const { html, text } = page({ yearly: year([short, short, ...WEEK]) });
  const said = `title="${text.incompleteRange(dayAt(356), dayAt(357))}"`;
  assert.equal(html.split(said).length - 1, 2, 'on messages and on output tokens');
  assert.ok(!page().html.includes(text.incomplete));
});

test('quartiles, not the largest day, set the shades', () => {
  const { quartiles, shadeOf } = loader({})('lib/usageChart.ts');
  const limits = quartiles([1, 2, 3, 4, 5, 6, 7, 1_000_000, 0, 0]);
  assert.deepEqual([0, 1, 2, 3, 4, 5, 6, 7, 1_000_000].map((amount) => shadeOf(amount, limits)), [0, 1, 1, 2, 2, 3, 3, 4, 4]);
  assert.deepEqual(quartiles([0, 0]), []);
  assert.equal(shadeOf(5, quartiles([5])), 1);
});

test('the axis ends above the largest amount, on round steps', () => {
  const { axisValues } = loader({})('lib/usageChart.ts');
  assert.deepEqual(axisValues([70]), [0, 20, 40, 60, 80]);
  assert.deepEqual(axisValues([9_800]), [0, 2_500, 5_000, 7_500, 10_000]);
  assert.deepEqual(axisValues([9]), [0, 5, 10, 15, 20]); // whole amounts, whole steps
  assert.deepEqual(axisValues([0.9]), [0, 0.25, 0.5, 0.75, 1]);
  assert.deepEqual(axisValues([0]), [0, 1, 2, 3, 4]);
  assert.deepEqual(axisValues([]), [0, 1, 2, 3, 4]);
});

test('a streak survives a morning without use', () => {
  const { streaks } = loader({})('lib/usageChart.ts');
  assert.deepEqual(streaks([true, true, true, false, true, true, false]), { current: 2, longest: 3 });
  assert.deepEqual(streaks([true, true, true, false, true, true, true]), { current: 3, longest: 3 });
  assert.deepEqual(streaks([true, true, false, false]), { current: 0, longest: 2 });
  assert.deepEqual(streaks([]), { current: 0, longest: 0 });
});

test('a request names its scope, and only its own scope stands in while it runs', async () => {
  const queries = [];
  const urls = [];
  const { useUsageSeries } = loader({
    '@tanstack/react-query': { useQuery: (options) => { queries.push(options); return options; } },
    '@/api/client': { apiFetch: async (url) => { urls.push(url); return { data: 'answer' }; } },
  })('api/usageSeries.ts');
  const whole = useUsageSeries('day', 365, 'model', { project: '', node: null });
  const before = useUsageSeries('hour', 24, 'project', { project: 'p 1', node: '' });
  assert.equal(await whole.queryFn(), 'answer');
  await before.queryFn();
  assert.deepEqual(urls, [
    '/api/usage/series?grain=day&span=365&group_by=model&project_id=',
    '/api/usage/series?grain=hour&span=24&group_by=project&project_id=p+1&origin=',
  ]);
  const resplit = useUsageSeries('day', 365, 'project', { project: '', node: null });
  assert.equal(resplit.placeholderData('earlier', { queryKey: whole.queryKey }), 'earlier');
  assert.equal(before.placeholderData('earlier', { queryKey: whole.queryKey }), undefined);
  assert.equal(whole.placeholderData(undefined, undefined), undefined);
});

test('the page has a route and stays out of the sidebar; the attribution page leads to it', () => {
  const source = (path) => readFileSync(resolve(SRC, path), 'utf8');
  assert.doesNotMatch(source('components/layout/AppSidebar.tsx'), /usage\/overview/);
  assert.match(source('App.tsx'), /path="usage\/overview"/);
  assert.match(source('pages/UsagePage.tsx'), /to="\/usage\/overview"/);
  assert.match(source('pages/UsageOverviewPage.tsx'), /to="\/usage"/);
});
