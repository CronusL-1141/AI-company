// The usage overview as rendered, in both languages. The answers follow
// aiteam.types.UsageSeries and PricingUsageSeries; tests/integration/test_usage_series_api.py
// and test_pricing_usage_series_api.py check the same fields against the real API.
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
// Answers of the two routes as the service gave them, by project: "unmetered" was last used through
// Codex 40 days ago and had a session today of a host never metered, "silent" one of Codex that left
// no usage, "idle" none at all; "edge" was used on another machine, before this one's first price list.
const RECORDED = JSON.parse(readFileSync(new URL('./fixtures/usage-series-answers.json', import.meta.url), 'utf8'));

const outputs = new Map();
/** A source as a module to run; compiled once, however many pages are opened. */
function compiled(path) {
  if (!outputs.has(path)) {
    outputs.set(path, ts.transpileModule(readFileSync(path, 'utf8'), { compilerOptions: {
      module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX,
    } }).outputText);
  }
  return outputs.get(path);
}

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
    const module = { exports: {} };
    cache.set(absolute, module);
    new Function('require', 'module', 'exports', compiled(absolute))((name) => {
      if (name === 'lucide-react') return icons;
      const local = name.startsWith('.') ? '@/' + resolve(dirname(absolute), name).slice(SRC.length) : name;
      if (local in mocks) return mocks[local];
      if (local.startsWith('@/components/ui/')) return ui;
      return local.startsWith('@/') ? load(local) : require(name);
    }, module, module.exports);
    return module.exports;
  };
}

const runtime = require('react/jsx-runtime');
/** The JSX runtime, keeping what each plain button named by a label does on a press, as the kit's buttons are kept. */
function pressable(controls) {
  const kept = (make) => (type, props, key) => {
    if (type === 'button' && props?.['aria-label'] && props.onClick) controls.set(props['aria-label'], props.onClick);
    return make(type, props, key);
  };
  return { ...runtime, jsx: kept(runtime.jsx), jsxs: kept(runtime.jsxs) };
}

/** The figures of the thirty days, as shown: a dash where there is nothing to count. */
const figuresOf = (html) => [...html.matchAll(/<dd class="num">(?:<span[^>]*>)*([^<]*)</g)].map(([, figure]) => figure);

const languages = {};
{
  const load = loader({});
  languages.zh = load('i18n/zh.ts').zh;
  languages.en = load('i18n/en.ts').en;
}

const value = (output, extra = {}) => ({ output_tokens: output, input_tokens: output * 100,
  cache_creation_tokens: 0, cache_read_tokens: output * 1000, requests: 3, ...extra });
const ALPHA = 'codex:alpha';
const BETA = `${CC}:beta`;
const MODELS = [
  { key: ALPHA, label: 'alpha', harness: 'codex', color: 1, members: [] },
  { key: BETA, label: 'beta', harness: CC, color: 2, members: [] },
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

/**
 * The amounts beside a series: the steps and groups are its own. `costs(start, key)` is what a
 * group's requests in a step come to, and how many of them have no amount.
 */
function amountsOf(series, costs = () => ['1.000000000000'], changes = {}) {
  const left = new Map();
  const buckets = series.buckets.map(({ start, values }) => {
    const unpriced = {};
    const amounts = Object.fromEntries(Object.entries(values).map(([key, { requests }]) => {
      const [amount, missing = amount === null ? requests : 0] = costs(start, key);
      if (missing > 0) {
        unpriced[key] = missing;
        left.set(key, (left.get(key) ?? 0) + missing);
      }
      return [key, { amount_usd: amount, priced_requests: requests - missing, unpriced_requests: missing, assumed_tier_requests: 0 }];
    }));
    return { start, values: amounts, unpriced };
  });
  return {
    basis: 'api_equivalent', currency: 'USD', buckets,
    unpriced: [...left].sort(([, a], [, b]) => b - a).map(([key, requests]) => (
      { key, harness: key.split(':')[0], model: key.split(':')[1] || null, requests })),
    unpriced_hosts: [], pending_requests: 0, catalog_version: 'list-2', first_catalogs: [],
    ...changes,
  };
}

/** The address as React Router keeps it: an update is a new entry of `history` unless it says `replace`. */
const routerOn = (history) => ({
  // The faces of usage: links by address, this page the current one.
  NavLink: ({ to, className, children }) => React.createElement('a', {
    href: to, className: typeof className === 'function' ? className({ isActive: to === '/usage/overview' }) : className }, children),
  useSearchParams: () => [history.at(-1), (update, { replace = false } = {}) => {
    const next = update(history.at(-1));
    if (replace) history.pop();
    history.push(next);
  }],
});

/** The page module with its answers, the computers imported, and the measure pressed. */
function page({
  lang = 'zh', yearly = year(WEEK), hourly = day({ 20: used({ 'codex:alpha': value(9) }) }), costs, amounts = {},
  imports = [], error = null, measure = 'amount', split = 'model', recorded = null,
  byProject = null, period = 'year', address = '', hosts = ['claude-code', 'codex'],
} = {}) {
  const t = languages[lang];
  const asked = [];
  const tips = [];
  const answers = { day: yearly, hour: hourly };
  const history = [new URLSearchParams(address)];
  const load = loader({
    react: { ...React, useState: (initial) => React.useState(({ amount: measure, model: split, year: period })[initial] ?? initial) },
    'react-router-dom': routerOn(history),
    '@/i18n': { useT: () => t, useLang: () => lang },
    '@/api/client': {},
    // Machines sync in every scenario here: no view of usage splits or narrows by them.
    '@/api/sync': { useSyncNodes: () => ({ data: { role: 'center', node_id: 'desk', nodes: ['desk', 'lab'], center_url: '' } }) },
    '@/api/usageTransfer': { useUsageImports: () => ({ data: imports }), useRefreshUsage: () => undefined },
    '@/api/usageSeries': {
      ...loader({ '@tanstack/react-query': {}, '@/api/client': {} })('api/usageSeries.ts'),
      useUsageSeries: (grain, span, split, scope, { fold = true, enabled = true } = {}) => {
        if (!enabled) return { data: undefined, error: null };
        asked.push({ grain, span, split, scope });
        if (!fold) return (typeof byProject === 'function' ? byProject(scope) : byProject) ?? { data: undefined, error: null };
        const usage = typeof answers[grain] === 'function' ? answers[grain](scope) : answers[grain];
        const data = recorded ? recorded[grain] : usage && { usage, amounts: amountsOf(usage, costs, amounts) };
        return { data: usage || recorded ? data : undefined, error, isPlaceholderData: false };
      },
      useUsageHarnesses: () => ({ data: hosts ?? undefined }),
    },
    '@/components/usage-overview/ChartTip': {
      useChartTip: () => ({ tip: null, bind: (content) => { tips.push(content); return {}; } }),
    },
  });
  const { UsageOverview } = load('components/usage-overview/UsageOverview.tsx');
  const render = (project, props) => renderToStaticMarkup(React.createElement(UsageOverview, { project, heading: null, ...props }));
  return { t, text: t.usageOverview, load, asked, tips, history, html: render(''), render };
}

const cell = (html, date) => html.match(new RegExp(`<rect data-day="${date}"[^>]*>`))[0];
const attribute = (tag, name) => tag.match(new RegExp(` ${name}="([^"]*)"`))?.[1];
const cellsOf = (html) => [...html.matchAll(/<rect data-day="[^>]*>/g)].map(([tag]) => tag);

test('opens on the amount; Tokens opens on its output layer', () => {
  const pressed = (html, label) => [...html.match(new RegExp(`role="group" aria-label="${label}"[^>]*>(.*?)</div>`))[1]
    .matchAll(/aria-pressed="(\w+)"[^>]*>([^<]+)</g)].filter(([, on]) => on === 'true').map(([, , name]) => name);
  for (const lang of ['zh', 'en']) {
    const opened = page({ lang });
    const { text } = opened;
    assert.deepEqual(pressed(opened.html, text.measureLabel), [text.measureAmount]);
    assert.ok(opened.html.includes(text.heatmapMeta(text.amountName)));
    assert.ok(opened.html.includes(text.last7Meta('≈ $1.00', '≈ $7.00')), 'a dollar a day');
    assert.deepEqual(opened.asked.map(({ grain, span, split }) => [grain, span, split]), [['day', 365, 'model'], ['hour', 24, 'model']]);

    const { html } = page({ lang, measure: 'tokens' });
    assert.deepEqual(pressed(html, text.measureLabel), ['Tokens']);
    assert.deepEqual(pressed(html, text.layerLabel), [text.layerOutput]);
    assert.ok(html.includes(text.heatmapMeta(`${text.layerOutput} Tokens`)));
    // 10 + 20 + ... + 70 output tokens; the input layer, a hundred times that, is not in it.
    assert.ok(html.includes(text.last7Meta('40', '280')), 'the week counts output tokens');
  }
});

test('each measure reads its own number, and the four layers are never added up', () => {
  const { load, t } = page();
  const { messagesMeasure, tokensMeasure } = load('components/usage-overview/measures.ts');
  const steps = [value(1_000, { cache_creation_tokens: null }), value(500, { cache_creation_tokens: null })]
    .map((usage) => used({ 'codex:alpha': usage }));
  const output = tokensMeasure(t, 'output_tokens').read(steps, null);
  assert.deepEqual([output.amount, output.text], [1_500, '1.5K']);
  assert.deepEqual(output.details.map((row) => row.value), ['1.5K', '150K', t.execution.notMeasured, '1.5M']);
  assert.equal(tokensMeasure(t, 'input_tokens').read(steps, null).amount, 150_000);
  const many = [used({ 'codex:alpha': value(1, { requests: 182_340 }) })];
  assert.equal(messagesMeasure(t).read(many, null).text, '182,340');
  assert.equal(messagesMeasure(t).read(many, `${CC}:beta`), null);
});

// ---------------------------------------------------------------- by project

// Four projects, two of them without a colour as beyond the seven, and usage without a project.
const OWNERS = [
  { key: 'p-ink', label: 'Ink', harness: null, color: 1, members: [] },
  { key: 'p-elm', label: 'Elm', harness: null, color: 2, members: [] },
  { key: 'p-gone-1234', label: null, harness: null, color: null, members: [] },
  { key: 'p-oak', label: 'Oak', harness: null, color: null, members: [] },
  { key: 'unassigned', label: null, harness: null, color: null, members: [] },
];
/** Elm was last used forty days ago; today Ink had the most messages, Oak the most output. */
const OWNED = {
  ...Object.fromEntries(Array.from({ length: 41 }, (_, index) => [index, {}])),
  0: used({ 'p-elm': value(5, { requests: 4_000 }) }),
  40: used({
    'p-ink': value(20, { requests: 900 }), 'p-oak': value(3_000, { requests: 30 }),
    'p-gone-1234': value(1, { requests: 2 }), unassigned: value(9_000, { requests: 700 }),
  }),
};
const PRICES = { 'p-elm': ['50000.004'], 'p-ink': ['1234.56', 12], 'p-oak': [null], 'p-gone-1234': ['0.42'], unassigned: ['99999'] };

function projectsPage({ owners = OWNERS, owned = OWNED, prices = PRICES, ...options } = {}) {
  const usage = year(owned, { group_by: 'project', groups: owners });
  // Whatever the split, the service names what has no amount by model.
  const amounts = amountsOf(usage, (_, key) => prices[key], {
    unpriced: [{ key: 'codex:alpha', harness: 'codex', model: 'alpha', requests: 42 }],
  });
  const opened = page({ ...options, byProject: { data: { usage, amounts }, error: null } });
  return { ...opened, html: opened.render('', { onProject: () => {} }) };
}

/** The rows of the card in order: whose, and the number beside the bar. */
const projectRows = (html) => [...html.matchAll(/<button[^>]*data-project="([^"]*)"[^>]*>(.*?)<\/button>/g)]
  .map(([, key, row]) => [key, ...[...row.matchAll(/data-cell="(?:name|figure)"[^>]*>(.*?)<\/span>/g)]
    .map(([, cellText]) => cellText.replace(/<[^>]*>/g, '').replaceAll('&gt;', '>').trim())]);

test('every project with usage has its own row: the most first, usage without a project last', () => {
  // Given a year in which more projects were used than the charts have colours for
  for (const lang of ['zh', 'en']) {
    // When the overview opens on the amount
    const { html, text } = projectsPage({ lang });

    // Then each has its row over the last year, its amount as an estimate, a lack of amounts as a dash
    assert.ok(html.includes(text.projects));
    assert.deepEqual(projectRows(html), [
      ['p-elm', 'Elm', '≈ $50,000'],
      ['p-ink', 'Ink', '≈ $1,235'],
      ['p-gone-1234', text.deletedProject('p-gone-1'), '≈ $0.42'],
      ['p-oak', 'Oak', '—'],
      ['unassigned', text.unassigned, '≈ $99,999'],
    ]);
  }
});

test('the rows follow the measure on the switch and the period on the card', () => {
  // When the page counts messages or output instead of dollars
  const messages = projectsPage({ measure: 'messages' });
  assert.deepEqual(projectRows(messages.html).map(([key, , figure]) => [key, figure]), [
    ['p-elm', '4,000'], ['p-ink', '900'], ['p-oak', '30'], ['p-gone-1234', '2'], ['unassigned', '700'],
  ]);
  assert.ok(messages.html.includes(messages.text.projectsSum(messages.text.measureMessages, '5,632')));
  const tokens = projectsPage({ measure: 'tokens' });
  assert.deepEqual(projectRows(tokens.html).map(([key, , figure]) => [key, figure]), [
    ['p-oak', '3K'], ['p-ink', '20'], ['p-elm', '5'], ['p-gone-1234', '1'], ['unassigned', '9K'],
  ]);

  // When the card shows thirty days, then Elm, last used forty days ago, has no row and is not in the sum
  const month = projectsPage({ period: 'month' });
  assert.deepEqual(projectRows(month.html).map(([key]) => key), ['p-ink', 'p-gone-1234', 'p-oak', 'unassigned']);
  assert.ok(month.html.includes(month.text.projectsSum(month.text.amountName, '≈ $101,234')));
});

test('bars are drawn against the largest, and one without an amount has none', () => {
  const widths = Object.fromEntries([...projectsPage().html.matchAll(/data-project="([^"]*)".*?width:([^;"]*)/g)].map(([, key, width]) => [key, width]));
  assert.equal(widths.unassigned, 'max(2px, 100%)');
  assert.ok(Math.abs(parseFloat(widths['p-elm'].slice(9)) - 50.0005) < 0.001);
  assert.equal(widths['p-oak'], '0');
});

test('pointing at a row gives its number in full, and how many requests are not in it', () => {
  const { tips, text } = projectsPage();
  assert.deepEqual(tips.find(({ title }) => title === 'Ink'), {
    title: 'Ink', rows: [{ label: text.amountName, value: '≈ $1,234.56' }],
    notes: [text.leftOut('12'), text.projectsHint],
  });
});

test('usage by project is asked unfolded, and only where a project can be chosen', () => {
  const asksByProject = ({ asked }) => asked.filter(({ split }) => split === 'project').length;
  const { html, text, asked } = projectsPage();
  assert.ok(html.includes(text.projects));
  assert.deepEqual(asked.at(-1), { grain: 'day', span: 365, split: 'project', scope: { project: '', harness: '' } });

  // A project's own usage tab, or one picked on the page: nothing to compare it with
  const tab = page();
  assert.equal(asksByProject(tab), 0);
  assert.ok(!tab.html.includes(text.projects));
  assert.ok(!tab.render('p-ink', { onProject: () => {} }).includes(text.projects));
  assert.equal(asksByProject(tab), 0);
});

test('usage by project says when it did not come, and leaves the rest of the page standing', () => {
  const opened = page({ byProject: { data: undefined, error: new Error('connection refused') } });
  const html = opened.render('', { onProject: () => {} });
  assert.match(html, /role="alert"[^>]*>[^<]*connection refused/);
  assert.ok(html.includes(opened.text.heatmap));
});

// ---------------------------------------------------------------- by provider

const pressedIn = (html, label) => [...html.match(new RegExp(`role="group" aria-label="${label}"[^>]*>(.*?)</div>`))?.[1]
  .matchAll(/aria-pressed="(\w+)"[^>]*>([^<]+)</g) ?? []].map(([, on, name]) => (on === 'true' ? `[${name}]` : name));

/** Messages of today by host and project; a page opened on it reads what the routes give for each request. */
const bothHosts = () => ({ [CC]: { 'p-ink': 40, 'p-elm': 2 }, codex: { 'p-ink': 300 } });
const PRICE = { [CC]: 2, codex: 5, 'new-host': 1 };

function answerOf(today, path) {
  const url = new URL(path, 'http://os');
  if (url.pathname === '/api/usage/imports') return { data: [], total: 0 };
  const ask = Object.fromEntries(url.searchParams);
  const groupOf = { model: (host) => (host === CC ? BETA : ALPHA), project: (_, project) => project, none: () => 'all' }[ask.group_by];
  const [messages, dollars] = [{}, {}];
  for (const [host, projects] of Object.entries(today)) {
    if (ask.harness && ask.harness !== host) continue;
    for (const [project, count] of Object.entries(projects)) {
      if (ask.project_id && ask.project_id !== project) continue;
      const key = groupOf(host, project);
      messages[key] = (messages[key] ?? 0) + count;
      dollars[key] = (dollars[key] ?? 0) + count * PRICE[host];
    }
  }
  const step = used(Object.fromEntries(Object.entries(messages).map(([key, count]) => [key, value(count, { requests: count })])));
  const changes = {
    group_by: ask.group_by, groups: [...MODELS, ...OWNERS].filter(({ key }) => key in messages),
    coverage: Object.fromEntries(Object.keys(today).map((host) => [host, {}])),
  };
  const usage = ask.grain === 'day' ? year([step], changes) : day({ 20: step }, changes);
  return { data: url.pathname === '/api/usage/series' ? usage : amountsOf(usage, (_, key) => [String(dollars[key])]) };
}

/**
 * The overview page over the real query client, short of a DOM. A component left out of a render loses its state
 * and its queries, as React drops them; what a render asks for and its effects run after it, until nothing moves.
 */
async function opened({ lang = 'zh', today = bothHosts(), address = '' } = {}) {
  const { QueryClient, QueryObserver, focusManager, onlineManager } = require('@tanstack/react-query');
  const t = languages[lang];
  const history = [new URLSearchParams(address)];
  const [requests, tips, controls, state] = [[], [], new Map(), new Map()];
  /** How many of the next usage reads the service fails (they are not tried again). */
  const service = { failing: 0 };
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: 30_000, retry: false } } });
  client.mount();
  let [html, pass, observers, asked, seen, effects] = ['', 0, [], 0, new Set(), []];
  const { SegmentedControl } = loader({})('components/shared/SegmentedControl.tsx');
  const load = loader({
    react: { ...React,
      // By what each starts as, which no two on this page share.
      useState: (initial) => {
        seen.add(initial);
        return [state.has(initial) ? state.get(initial) : initial, (next) => { state.set(initial, next); }];
      },
      useEffect: (run) => { effects.push(run); },
    },
    'react/jsx-runtime': pressable(controls),
    'react-router-dom': routerOn(history),
    '@tanstack/react-query': {
      useQueryClient: () => client,
      useQuery: (options) => {
        const place = asked++;
        if (observers[place]) observers[place].observer.setOptions(options);
        else observers[place] = { observer: new QueryObserver(client, options), stop: null };
        return observers[place].observer.getOptimisticResult(client.defaultQueryOptions(options));
      },
    },
    '@/i18n': { useT: () => t, useLang: () => lang },
    '@/api/client': { ApiHttpError: class ApiHttpError extends Error {}, apiFetch: async (path) => {
      requests.push({ pass, path });
      if (service.failing > 0 && path.startsWith('/api/usage/series')) { service.failing -= 1; throw new Error('service down'); }
      return answerOf(today, path);
    } },
    '@/api/sync': { useSyncNodes: () => ({ data: undefined }) },
    '@/api/projects': { useProjects: () => ({ data: { data: [] } }) },
    '@/components/shared/SegmentedControl': { SegmentedControl: (props) => {
      controls.set(props.label, props.onChange);
      return React.createElement(SegmentedControl, props);
    } },
    '@/components/ui/button': { Button: (props) => { controls.set(props['aria-label'], props.onClick); return null; } },
    '@/components/usage-overview/ChartTip': {
      useChartTip: () => ({ tip: null, bind: (content) => { tips.push(content); return {}; } }),
    },
    '@/components/usage-overview/UsageTransferControls': { UsageTransferControls: () => null },
    '@/components/usage-overview/ImportedComputers': { ImportedComputers: () => null },
  });
  const { UsageOverviewPage } = load('pages/UsageOverviewPage.tsx');
  const drop = (from) => { for (const { stop } of observers.splice(from)) stop?.(); };
  const quiet = async () => { do await new Promise((resolve) => { setTimeout(resolve); }); while (client.isFetching() > 0); };
  const settle = async () => {
    await quiet();
    for (let last = null; last !== html + history.at(-1) + requests.length;) {
      last = html + history.at(-1) + requests.length;
      [asked, seen, effects] = [0, new Set(), []];
      pass += 1;
      tips.length = 0;
      html = renderToStaticMarkup(React.createElement(UsageOverviewPage));
      drop(asked);
      for (const initial of [...state.keys()]) if (!seen.has(initial)) state.delete(initial);
      for (const each of observers) each.stop ??= each.observer.subscribe(() => {});
      for (const run of effects) run();
      await quiet();
    }
  };
  await settle();
  return {
    t, text: t.usageOverview, today, history, requests, tips, service,
    get html() { return html; },
    async press(label, choice) { controls.get(label)(choice); await settle(); },
    async go(change) { change(history); await settle(); },
    async leave() { drop(0); state.clear(); await quiet(); },
    open: settle,
    /** The window loses and regains the focus, the machine its network. */
    async comeBack() {
      for (const on of [false, true]) { focusManager.setFocused(on); onlineManager.setOnline(on); }
      await settle();
    },
  };
}

test('opening the page reads every part once and together; staying on it reads nothing more', async (context) => {
  context.mock.timers.enable({ apis: ['Date'] });
  const page = await opened();
  const paths = () => page.requests.map(({ path }) => path).sort();
  // Given a page just opened: each part was asked for once, at the same moment
  const once = paths();
  assert.equal(new Set(once).size, once.length);
  assert.equal(once.filter((path) => path.includes('fold=false')).length, 2, 'the projects, and what they cost');
  assert.equal(new Set(page.requests.map(({ pass }) => pass)).size, 1);

  // When minutes pass, and the user comes back to the window, then nothing is read
  page.today.codex['p-ink'] = 400;
  context.mock.timers.tick(600_000);
  await page.comeBack();
  assert.deepEqual(paths(), once);

  // When the page is left and opened again, even at once, then all of it is read again
  await page.leave();
  page.requests.length = 0;
  await page.open();
  assert.deepEqual(paths(), once);
  assert.ok(page.html.includes(page.text.projectsSum(page.text.amountName, '≈ $2,084')));
});

test('the refresh button brings every part up to date', async () => {
  const page = await opened();
  const { text } = page;
  const says = (sum, week) => {
    assert.ok(figuresOf(page.html).includes(sum), 'thirty days');
    assert.ok(page.html.includes(text.projectsSum(text.amountName, sum)), 'the projects');
    assert.ok(page.html.includes(text.last7Meta(week, sum)), 'the week');
    assert.ok(page.tips.some(({ title, rows }) => title.startsWith('12-16 02') && rows[0].value === `${sum}.00`), 'the hour');
  };
  says('≈ $1,584', '≈ $226');
  const once = page.requests.map(({ path }) => path).sort();
  page.requests.length = 0;
  page.today.codex['p-ink'] = 400;
  await page.press(text.refresh);
  says('≈ $2,084', '≈ $298');
  assert.deepEqual(page.requests.map(({ path }) => path).sort(), once, 'the imported computers too');
});

test('a refresh by hand says when it read, and says so when it could not', async () => {
  const page = await opened();
  const { text } = page;
  const told = (html) => html.match(/<span role="(status|alert)"[^>]*>([^<]*)<\/span>/)?.slice(1);
  assert.equal(told(page.html), undefined, 'nothing is told before a refresh');
  await page.press(text.refresh);
  const [role, said] = told(page.html);
  assert.equal(role, 'status');
  assert.match(said, new RegExp(`^${text.refreshed('(\\d{2}:\\d{2})')}$`));
  page.service.failing = 1;
  await page.press(text.refresh);
  assert.deepEqual(told(page.html), ['alert', text.refreshFailed]);
  await page.leave();
});

test('the provider switch counts one host alone in every part of the page', async () => {
  for (const lang of ['zh', 'en']) {
    // Given a page opened on everything
    const page = await opened({ lang });
    const { text } = page;
    assert.deepEqual(pressedIn(page.html, text.providerLabel), [`[${text.allProviders}]`, 'Claude', 'Codex']);
    assert.deepEqual(projectRows(page.html).map(([key, , figure]) => [key, figure]), [['p-ink', '≈ $1,580'], ['p-elm', '≈ $4.00']]);
    await page.press(text.measureLabel, 'messages');

    // When it is on Claude, or on Codex
    for (const [harness, name, other, sum, rows] of [
      [CC, 'Claude', 'alpha', '42', [['p-ink', '40'], ['p-elm', '2']]], ['codex', 'Codex', 'beta', '300', [['p-ink', '300']]],
    ]) {
      page.requests.length = 0;
      await page.press(text.providerLabel, harness);
      // Then each request is for that host, and the tiles, the projects, the week and the table hold its numbers alone
      assert.ok(page.requests.length === 6 && page.requests.every(({ path }) => path.includes(`harness=${harness}`)));
      assert.deepEqual(pressedIn(page.html, text.providerLabel), [text.allProviders, 'Claude', 'Codex'].map((each) => (each === name ? `[${each}]` : each)));
      assert.ok(figuresOf(page.html).includes(sum), `${name}: thirty days`);
      assert.deepEqual(projectRows(page.html).map(([key, , figure]) => [key, figure]), rows);
      assert.ok(page.html.includes(text.last7Meta(String(Math.round(sum / 7)), sum)));
      assert.ok(!prose(page.html).includes(other), `${name}: nothing of the other host in the legend or the table`);
      const ofToday = page.tips.filter(({ title }) => title.startsWith(dayAt(364)) || title.startsWith('12-16 02'));
      assert.ok(ofToday.length >= 2 && ofToday.every(({ rows: [first] }) => first.value === sum));
    }
  }
});

test('the provider goes into the address without a step of history, and narrows along with a project', async () => {
  const page = await opened({ address: 'project=p-ink&keep=1' });
  const address = () => [page.history.length, page.history[0].toString()];
  page.requests.length = 0;
  await page.press(page.text.providerLabel, CC);
  assert.deepEqual(address(), [1, `project=p-ink&keep=1&harness=${CC}`]);
  assert.ok(page.requests.length === 4 && page.requests.every(({ path }) => path.includes(`project_id=p-ink&harness=${CC}`)));
  await page.press(page.text.providerLabel, '');
  assert.deepEqual(address(), [1, 'project=p-ink&keep=1']);
});

test('the period of the projects stays through other providers and projects', async () => {
  const page = await opened();
  const { text } = page;
  const period = () => pressedIn(page.html, text.periodLabel);
  const month = [`[${text.periodMonth}]`, text.periodYear];
  assert.deepEqual(period(), [text.periodMonth, `[${text.periodYear}]`]);
  await page.press(text.periodLabel, 'month');
  assert.deepEqual(period(), month);
  await page.press(text.providerLabel, CC);
  assert.deepEqual(period(), month, 'another provider');
  await page.go((history) => history.push(new URLSearchParams('project=p-ink')));
  assert.ok(!page.html.includes(text.periodLabel));
  await page.go((history) => history.pop());
  assert.deepEqual(period(), month, 'Back from a project');
});

test('a single host on record leaves nothing to switch; the choice stays offered where it finds nothing', async () => {
  const single = await opened({ today: { codex: { 'p-ink': 3 } } });
  assert.ok(!single.html.includes(single.text.providerLabel));
  // A host with no name of its own here still gets its place, and one without usage in this project stays chosen.
  const page = await opened({ today: { ...bothHosts(), 'new-host': {} }, address: 'harness=codex&project=p-elm' });
  assert.deepEqual(pressedIn(page.html, page.text.providerLabel), [page.text.allProviders, 'Claude', '[Codex]', 'new-host']);

  // Nor does it go while the hosts are unknown, or where the rest of the page did not come.
  const none = { groups: [], coverage: {}, recorded_from: null, last_used_at: null };
  const { text, html } = pageOn({ yearly: year([], none), hourly: day({}, none) });
  assert.ok(html.includes(`>${text.emptyScope}<`) && !html.includes(text.emptyFresh));
  assert.deepEqual(pressedIn(html, text.providerLabel), [text.allProviders, 'Claude', '[Codex]']);
  assert.deepEqual(pressedIn(pageOn({ error: new Error('boom') }).html, text.providerLabel), [text.allProviders, 'Claude', '[Codex]']);
});

/** A page of set answers with Codex in its address. */
function pageOn(options) {
  return page({ address: 'harness=codex', ...options });
}

test('a provider whose usage is gone gives way to all of them', async () => {
  // Given Codex chosen, and its usage only from an imported computer
  for (const [left, switches] of [[{ [CC]: { 'p-ink': 40 } }, false], [{ [CC]: { 'p-ink': 40 }, 'new-host': { 'p-elm': 2 } }, true]]) {
    const page = await opened({ address: 'keep=1&harness=codex', today: { ...left, codex: { 'p-ink': 300 } } });
    const { text, today } = page;
    await page.press(text.measureLabel, 'messages');
    assert.ok(figuresOf(page.html).includes('300'));

    // When that computer is removed, which reads everything again
    delete today.codex;
    await page.press(text.refresh);

    // Then the rest of the usage is shown, and the address no longer names Codex
    assert.deepEqual(page.history.map(String), ['keep=1']);
    assert.ok(figuresOf(page.html).includes(String(switches ? 42 : 40)));
    assert.equal(page.html.includes(text.providerLabel), switches);
  }
});

// ---------------------------------------------------------------- amounts

/** The text of a page without its markup. */
const prose = (html) => html.replace(/<[^>]+>/g, ' ');
const column = (html, date) => html.match(new RegExp(`<g data-step="${date}"[^>]*>.*?</g>`))[0];

test('a day is the exact sum of its amounts, the same in the heatmap, the week and the table', () => {
  // Added up as floats these three round to $7,596.30.
  const usd = { [ALPHA]: '0.040000000000', [BETA]: '0.030000000000', 'codex:gamma': '7596.235000000000' };
  const today = used({ [ALPHA]: value(1), [BETA]: value(1), 'codex:gamma': value(1) });
  const groups = [...MODELS, { key: 'codex:gamma', label: 'gamma', harness: 'codex', color: 3, members: [] }];
  for (const lang of ['zh', 'en']) {
    const { html, tips, text } = page({ lang, yearly: year([today], { groups }), costs: (_, key) => [usd[key]] });
    const ofToday = tips.filter(({ title }) => title.startsWith(dayAt(364)));
    assert.deepEqual(ofToday.map(({ rows }) => [rows[0].label, rows[0].value]), [
      [text.amountName, '≈ $7,596.31'], [text.amountName, '≈ $7,596.31'],
    ], 'the day in the heatmap and its column');
    assert.deepEqual(ofToday[1].rows.slice(1).map(({ label, value: shown }) => [label, shown]),
      [['gamma', '≈ $7,596.24'], ['beta', '≈ $0.03'], ['alpha', '≈ $0.04']]);
    assert.ok(html.includes(text.last7Meta('≈ $1,085', '≈ $7,596')));
    assert.match(html, /data-ui="TableCell"[^>]*>\$7,596\.24</, 'a table gives the figure alone');
    assert.match(html, />\$8,000<\/text>/, 'and so does an axis');
  }
});

test('requests without an amount are left out, which a tip says in one sentence', () => {
  const week = [used({ [ALPHA]: value(1) }), used({ [ALPHA]: value(1), [BETA]: value(1) })];
  const costs = (start, key) => (key === BETA ? [null] : ['5.000000000000', start === dayAt(364) ? 1 : 0]);
  for (const lang of ['zh', 'en']) {
    const { html, tips, text } = page({ lang, yearly: year(week), costs });
    const [before, today] = [dayAt(363), dayAt(364)].map((date) => tips.filter(({ title }) => title.startsWith(date)));
    assert.deepEqual(before.map(({ rows, notes }) => [rows[0].value, notes]), [['≈ $5.00', []], ['≈ $5.00', []]]);
    assert.deepEqual(today.map(({ rows, notes }) => [rows[0].value, notes]), [
      ['≈ $5.00', [text.leftOut('4')]], ['≈ $5.00', [text.leftOut('4'), text.stepSoFar]],
    ]);
    assert.deepEqual(today[1].rows.slice(1).map(({ label, value: shown }) => [label, shown]), [['beta', '—'], ['alpha', '≈ $5.00']]);
    assert.ok(html.includes(text.last7Meta('≈ $1.43', '≈ $10')));
    // Said where a number is pointed at and nowhere else: the tip of the thirty days is in the markup, the table has none.
    assert.equal(html.split(text.leftOut('4')).length - 1, 1);
    assert.match(html, new RegExp(`data-ui="TableCell"[^>]*>${text.stepSoFar}<`), 'the table still says that today is not over');
  }
});

test('a day whose usage has no amount shows a dash, and neither $0 nor a lack of use', () => {
  const week = [used({ [BETA]: value(1) }), used({ [ALPHA]: value(1), [BETA]: value(1) })];
  const { html, tips, text } = page({ yearly: year(week), costs: (_, key) => (key === BETA ? [null] : ['5.000000000000']) });
  const alone = tips.filter(({ title }) => title.startsWith(dayAt(363)));
  assert.deepEqual(alone.map(({ rows, notes }) => [rows.map((row) => row.value), notes]), [
    [['—'], [text.leftOut('3')]], [['—'], [text.leftOut('3')]],
  ]);
  assert.equal(attribute(cell(html, dayAt(363)), 'data-shade'), '0');
  assert.match(html, /data-ui="TableCell"[^>]*>—</);
});

test('usage without any amount yet points to the other measures instead of drawing nothing', () => {
  for (const lang of ['zh', 'en']) {
    const all = { lang, yearly: year([used({ [BETA]: value(1) })]), hourly: day({ 20: used({ [BETA]: value(1) }) }),
      costs: () => [null] };
    const { html, text } = page(all);
    assert.equal(prose(html).split(text.noAmounts).length - 1, 2, 'in place of both column charts');
    assert.ok(prose(html).includes(text.noAmountsHint));
    assert.ok(html.includes(text.last7Meta('—', '—')));
    assert.doesNotMatch(prose(html), /\$\d/);
    const tokens = page({ ...all, measure: 'tokens' });
    assert.ok(!prose(tokens.html).includes(text.noAmounts) && tokens.html.includes('<g data-step'));
  }
});

test('days without usage cost nothing, which is not the same as no amount', () => {
  const { html, tips, text } = page({ yearly: year([used({ [ALPHA]: value(1) }), ...Array.from({ length: 7 }, () => ({}))]) });
  assert.ok(html.includes(text.last7Meta('$0', '$0')));
  assert.equal(attribute(cell(html, dayAt(364)), 'data-shade'), '0');
  assert.deepEqual(tips.find(({ title }) => title === dayAt(364)), { title: dayAt(364), rows: [], notes: [text.stepNothing] });
});

test('usage nobody metered is no zero, in any measure, and the day is not said to be without use', () => {
  for (const lang of ['zh', 'en']) {
    for (const measure of ['amount', 'tokens', 'messages']) {
      const zero = { amount: '$0', tokens: '0', messages: '0' }[measure];
      for (const project of ['unmetered', 'silent']) {
        const { html, text } = page({ lang, measure, recorded: RECORDED[project] });
        const said = `${lang} ${measure} ${project}`;
        assert.deepEqual(figuresOf(html).slice(0, 3), ['—', '—', '—'], `${said}: amount, messages and output of thirty days`);
        assert.ok(html.includes(text.last7Meta('—', '—')), said);
        assert.ok(prose(html).includes(text.unmeteredDay) && !prose(html).includes(text.emptyDay), said);
        assert.ok(prose(html).includes(text.unmeteredDayHint('11-06 09:00')), said);
      }
      const { html, text } = page({ lang, measure, recorded: RECORDED.idle });
      assert.deepEqual(figuresOf(html).slice(0, 3), ['$0', '0', '0']);
      assert.ok(html.includes(text.last7Meta(zero, zero)));
      assert.ok(prose(html).includes(text.emptyDay) && !prose(html).includes(text.unmeteredDay));
    }
  }
});

test('a group pressed is not at zero where a session went unmetered', () => {
  const yearly = year([...WEEK.slice(0, 6), { state: 'unmeasured', complete: false, active: true, unmeasured: { [CC]: 1 } }]);
  const { load, t } = page({ yearly });
  const { headline, messagesMeasure } = load('components/usage-overview/measures.ts');
  const of = (steps) => headline(messagesMeasure(t), steps, messagesMeasure(t).read(steps, `${CC}:beta`));
  assert.deepEqual([of(yearly.buckets.slice(-2, -1)), of(yearly.buckets.slice(-2))], ['0', '—']);
});

test('a group pressed in the legend has its own amount and its own gap', () => {
  const yearly = year([used({ [ALPHA]: value(1), [BETA]: value(1) })]);
  const { load, t, tips } = page({ yearly });
  const { amountMeasure } = load('components/usage-overview/amountMeasure.ts');
  const { shownGroups } = load('components/usage-overview/seriesView.ts');
  const { YearCard } = load('components/usage-overview/YearCard.tsx');
  const measure = amountMeasure(t, [amountsOf(yearly, (_, key) => (key === BETA ? ['2.500000000000', 1] : ['5.000000000000', 2]))]);
  tips.length = 0;
  renderToStaticMarkup(React.createElement(YearCard, { series: yearly, measure, only: shownGroups(yearly, t)[1] }));
  const { rows, notes } = tips.at(-1);
  assert.equal(rows[0].value, '≈ $2.50');
  assert.deepEqual(notes, [t.usageOverview.leftOut('1')]);
});

test('amounts add up digit by digit, however the service writes them', () => {
  const { formatUsd, roundUsd, sumUsd } = loader({})('lib/usd.ts');
  assert.equal(sumUsd(['0.100000000000', '0.200000000000']), '0.300000000000');
  // More digits than a float holds, and the smallest unit, which may come with an exponent.
  assert.equal(sumUsd(['9007199254740993.000000000001', '1E-12', '2']), '9007199254740995.000000000002');
  assert.equal(sumUsd([]), '0.000000000000');
  assert.throws(() => sumUsd(['-1']));
  assert.deepEqual(['7596.804999999999', '7596.805', '0.009999999999', '0.000000000000'].map(formatUsd), ['$7,596.80', '$7,596.81', '< $0.01', null]);
  assert.deepEqual([0, 0.004, 1.5, 9.99, 10, 4_812.4].map(roundUsd), ['$0', '< $0.01', '$1.50', '$9.99', '$10', '$4,812']);
});

test('a tip sits beside its mark and stays inside the window', () => {
  const { placeBeside } = loader({})('lib/usageChart.ts');
  const tip = { width: 125, height: 60 };
  const view = { width: 1280, height: 800 };
  const mark = (left, top = 300) => ({ left, top, width: 12, height: 12 });
  assert.deepEqual(placeBeside(mark(400), tip, view), { left: 418, top: 300 });
  // At the right edge it turns to the left of the mark, as close as on the right.
  assert.deepEqual(placeBeside(mark(1240), tip, view), { left: 1109, top: 300 });
  assert.deepEqual(placeBeside(mark(400, 780), tip, view), { left: 418, top: 732 });
  // A window too narrow for either side: below the mark, or above it at the bottom.
  const phone = { width: 200, height: 800 };
  assert.deepEqual(placeBeside(mark(100), tip, phone), { left: 67, top: 318 });
  assert.deepEqual(placeBeside(mark(100, 780), tip, phone), { left: 67, top: 714 });
});

// ---------------------------------------------------------------- what every measure shares

test('a day without usage is an empty cell that says so, whatever the reason there is none', () => {
  const alpha = { 'codex:alpha': value(10) };
  for (const lang of ['zh', 'en']) {
    const { html, tips, text } = page({ lang, measure: 'tokens', yearly: year([
      { state: 'unmeasured', complete: false, active: true, unmeasured: { [CC]: 2 } },
      used(alpha, { state: 'partial', complete: false, unmeasured: { [CC]: 1 } }),
      {},
      used(alpha),
    ]) });
    const says = (date) => tips.find(({ title }) => title === date);
    const [empty, ...others] = [360, 361, 363].map((index) => attribute(cell(html, dayAt(index)), 'style'));
    assert.ok(others.every((look) => look === empty));
    for (const index of [360, 361, 363]) {
      assert.deepEqual(says(dayAt(index)), { title: dayAt(index), rows: [], notes: [text.stepNothing] });
    }
    // A day with usage has its shade and its numbers, however complete they are.
    const [partly, wholly] = [362, 364].map((index) => attribute(cell(html, dayAt(index)), 'style'));
    assert.ok(partly === wholly && partly !== empty);
    assert.deepEqual([says(dayAt(362)).rows[0].value, says(dayAt(362)).notes], ['10', []]);
    assert.equal(says(dayAt(364)).rows.length, 4);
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

test('three empty states say three things', () => {
  const none = { groups: [], coverage: {}, recorded_from: null, last_used_at: null };
  for (const lang of ['zh', 'en']) {
    const empty = { lang, yearly: year([], none), hourly: day({}, none) };
    const fresh = page(empty);
    const { text } = fresh;
    assert.equal(fresh.html.split(text.emptyFresh).length - 1, 2, 'in place of both column charts');
    assert.ok(fresh.html.includes(text.emptyFreshHint));
    assert.equal(fresh.html.split('>—<').length - 1, 5, 'no number is made up');
    assert.ok(cellsOf(fresh.html).every((tag) => attribute(tag, 'data-shade') === '0'));

    const project = page(empty).render('p-1');
    const says = (html, title) => html.includes(`>${title}<`);
    assert.ok(says(project, text.emptyProject) && !says(project, text.emptyFresh));
    const provider = page({ ...empty, address: 'harness=codex' }).html;
    assert.ok(says(provider, text.emptyScope) && !says(provider, text.emptyFresh));

    const quiet = page({ lang, hourly: day() });
    assert.ok(says(quiet.html, text.emptyDay) && says(quiet.html, text.emptyDayHint('12-15 21:45')));
    assert.ok(!says(quiet.html, text.emptyFresh) && quiet.html.includes(text.last7Meta('≈ $1.00', '≈ $7.00')));
  }
});

test('no state of the page marks a number as a bound or tells where this data came from', () => {
  const gaps = { pending_requests: 12, unpriced_hosts: [CC], first_catalogs: [{ origin: 'desk', harness: CC, version: 'list-1', in_use_from: '2026-12-11T05:19:19-08:00' }] };
  const unmetered = { state: 'unmeasured', complete: false, active: true, unmeasured: { [CC]: 2 } };
  const partly = used({ [ALPHA]: value(1), [BETA]: value(2) }, { state: 'partial', complete: false, unmeasured: { [CC]: 1 } });
  const none = { groups: [], coverage: {}, recorded_from: null, last_used_at: null };
  const states = [
    {}, { amounts: gaps }, { yearly: year([unmetered, partly]), amounts: gaps }, { yearly: year([partly]), costs: () => [null], amounts: gaps },
    { yearly: year([partly]), costs: (_, key) => ['0.001', key === BETA ? 2 : 1] }, { yearly: year([], none), hourly: day({}, none) },
    { error: new Error('boom') }, { yearly: () => undefined }, ...Object.values(RECORDED).map((recorded) => ({ recorded })),
  ];
  for (const lang of ['zh', 'en']) for (const measure of ['amount', 'tokens', 'messages']) for (const state of states) {
    for (const { html, tips } of [page({ lang, measure, ...state }), projectsPage({ lang, measure, ...state })]) {
      const said = (html + JSON.stringify(tips)).replaceAll('&lt;', '<').replaceAll('&gt;', '>');
      assert.doesNotMatch(said, /[≥△]|>=/);
      assert.doesNotMatch(said, /list-[12]|openai-|UTC[-+]|aiteam usage/);
      // Wherever an amount is read on its own it is an estimate; a table and an axis give the figure alone.
      const read = said.replace(/data-ui="TableCell"[^>]*>[^<]*(?=<)|<text.*?<\/text>/gs, '');
      for (const [figure] of read.matchAll(/(?:≈ |< )?\$[\d.,]+/g)) assert.match(figure, /^≈ |^< \$0\.01$|^\$0$/);
    }
  }
});

test('a failed request shows the error and no earlier numbers', () => {
  const { html, t } = page({ error: new Error('boom') });
  assert.ok(html.includes(t.common.loadFailed('boom')));
  assert.equal(cellsOf(html).length, 0);
});

test('usage splits by model, and by project where there are several; never by machine, imported or synced', () => {
  const offered = (html, text) => {
    const group = html.match(new RegExp(`role="group" aria-label="${text.splitLabel}"[^>]*>(.*?)</div>`));
    return group ? [...group[1].matchAll(/>([^<]+)<\/button>/g)].map(([, label]) => label) : [];
  };
  const imports = [{
    computer_id: 'other-machine', name: 'Studio workstation', projects: [], complete: true,
    requests: 3, first_bucket: '2026-12-16T00:00:00Z', last_bucket: '2026-12-16T00:00:00Z',
    exported_at: '2026-12-16T04:00:00Z', imported_at: '2026-12-16T04:00:00Z',
  }];
  for (const lang of ['zh', 'en']) {
    // Two machines sync (see page()); a computer imported changes nothing either.
    for (const one of [page({ lang }), page({ lang, imports })]) {
      const { text } = one;
      assert.deepEqual(offered(one.html, text), [text.byModel, text.byProject]);
      assert.deepEqual(offered(one.render('p-1'), text), [], 'one project: one split, no control');
      assert.ok(one.asked.every(({ split }) => split !== 'node'));
    }
  }
});

test('a pressed legend entry narrows the heatmap and fades the other bars', () => {
  const yearly = year([
    used({ 'codex:alpha': value(10) }),
    used({ 'codex:alpha': value(10), [`${CC}:beta`]: value(500) }),
  ]);
  const { load, t, tips } = page({ yearly });
  const { shownGroups } = load('components/usage-overview/seriesView.ts');
  const { tokensMeasure } = load('components/usage-overview/measures.ts');
  const groups = shownGroups(yearly, t);
  const beta = groups[1];
  const measure = tokensMeasure(t, 'output_tokens');
  tips.length = 0;
  const { YearCard } = load('components/usage-overview/YearCard.tsx');
  const map = renderToStaticMarkup(React.createElement(YearCard, { series: yearly, measure, only: beta }));
  assert.equal(attribute(cell(map, dayAt(363)), 'data-shade'), '0');
  assert.notEqual(attribute(cell(map, dayAt(364)), 'data-shade'), '0');
  assert.ok(map.includes(t.usageOverview.onlyGroup('beta')));
  assert.deepEqual(tips.at(-2), { title: `${dayAt(363)} · beta`, rows: [], notes: [t.usageOverview.stepNothing] });
  assert.equal(tips.at(-1).rows[0].value, '500');

  const { stepColumn } = load('components/usage-overview/seriesView.ts');
  const drawn = stepColumn(yearly.buckets[364], groups, measure, { label: '', title: '', only: beta.key, soFar: true, t });
  assert.deepEqual(drawn.parts.map(({ key, faded }) => [key, faded]), [['codex:alpha', true], [beta.key, false]]);
  assert.deepEqual(drawn.tip.notes, [t.usageOverview.stepSoFar]);
});

test('groups without a name of their own say what they are', () => {
  const { load, t, text } = page();
  const { shownGroups } = load('components/usage-overview/seriesView.ts');
  const named = (split, groups) => shownGroups(year([], { group_by: split,
    groups: groups.map((group) => ({ label: null, harness: null, color: null, members: [], ...group })) }), t)
    .map(({ name, fill }) => [name, fill]);
  assert.deepEqual(named('project', [{ key: 'unassigned' }, { key: '4e88824b-0000', color: 3 }, { key: 'other' }]), [
    [text.unassigned, 'var(--series-unassigned)'],
    [text.deletedProject('4e88824b'), 'var(--series-3)'],
    [text.other, 'var(--series-other)'],
  ]);
  const [other] = shownGroups(year([], { groups: [{ key: 'other', label: null, harness: null, color: null,
    members: [{ key: 'codex:m-9', label: 'm-9', harness: 'codex', requests: 1200 }] }] }), t);
  assert.deepEqual(other.holds, [{ label: 'm-9', value: `1,200 ${text.measureMessages}` }]);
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
    '@/api/client': { apiFetch: async (url) => { urls.push(url); return { data: url.split('?')[0] }; } },
  })('api/usageSeries.ts');
  const whole = useUsageSeries('day', 365, 'model', { project: '', harness: '' });
  const before = useUsageSeries('hour', 24, 'project', { project: 'p 1', harness: 'codex' });
  // The usage and its amounts are one answer, so a new split never shows one without the other.
  assert.deepEqual(await whole.queryFn(), { usage: '/api/usage/series', amounts: '/api/pricing/usage-series' });
  await before.queryFn();
  assert.deepEqual(urls, [
    '/api/usage/series?grain=day&span=365&group_by=model&project_id=',
    '/api/pricing/usage-series?grain=day&span=365&group_by=model&project_id=',
    '/api/usage/series?grain=hour&span=24&group_by=project&project_id=p+1&harness=codex',
    '/api/pricing/usage-series?grain=hour&span=24&group_by=project&project_id=p+1&harness=codex',
  ]);
  const resplit = useUsageSeries('day', 365, 'project', { project: '', harness: '' });
  assert.equal(resplit.placeholderData('earlier', { queryKey: whole.queryKey }), 'earlier');
  const codex = useUsageSeries('day', 365, 'model', { project: '', harness: 'codex' });
  assert.equal(codex.placeholderData('earlier', { queryKey: whole.queryKey }), undefined, "one host's is not everyone's");
  assert.equal(before.placeholderData('earlier', { queryKey: whole.queryKey }), undefined);
  assert.equal(whole.placeholderData(undefined, undefined), undefined);
});

test('the navigation has one entry for usage over time, and the address of the page it replaced leads there', () => {
  const source = (path) => readFileSync(resolve(SRC, path), 'utf8');
  const entries = [...source('components/layout/navigation.ts').matchAll(/path: '(\/usage[^']*)'[^}]*title: '(\w+)'/g)];
  assert.deepEqual(entries.map(([, path, title]) => [title, path]), [
    ['usageOverview', '/usage/overview'], ['accountUsage', '/usage/accounts'],
  ]);
  assert.match(source('App.tsx'), /path="usage\/overview" element=\{<ErrorBoundary><UsageOverviewPage \/>/);
  assert.match(source('App.tsx'), /path="usage" element=\{<Navigate to="\/usage\/overview" replace \/>/);
});

test('a request for every group apart says so, and is not the folded one', async () => {
  const urls = [];
  const { useUsageSeries } = loader({
    '@tanstack/react-query': { useQuery: (options) => options },
    '@/api/client': { apiFetch: async (url) => { urls.push(url); return { data: null }; } },
  })('api/usageSeries.ts');
  const folded = useUsageSeries('day', 365, 'project', { project: '', harness: '' });
  const apart = useUsageSeries('day', 365, 'project', { project: '', harness: '' }, { fold: false });
  await apart.queryFn();
  assert.deepEqual(urls.map((url) => new URL(url, 'http://os').searchParams.get('fold')), ['false', 'false']);
  assert.notDeepEqual(apart.queryKey, folded.queryKey);
});

test('usage file transfer uploads the original file and pages imports', async () => {
  // Given more imported computers than one page and a file picked in the browser.
  const picked = new Blob(['usage file'], { type: 'application/gzip' });
  const computer = (index) => ({
    computer_id: 'computer-' + index, name: 'Computer ' + index, requests: index,
    first_bucket: null, last_bucket: null, exported_at: '2026-12-15T10:30:00Z',
    imported_at: '2026-12-15T10:31:00Z', complete: true, projects: [],
  });
  const first = Array.from({ length: 100 }, (_, index) => computer(index));
  const result = { computer_id: 'computer-100', name: 'Computer 100', added_requests: 100, existing_requests: 2 };
  const requests = [];
  const load = loader({
    '@tanstack/react-query': { useQuery: (options) => options },
    '@/api/client': {
      apiFetch: async (path, options) => {
        requests.push({ path, options });
        if (options?.method === 'POST') return { success: true, data: result, message: '' };
        if (path === '/api/usage/imports?offset=0') return { success: true, data: first, total: 101, message: '' };
        if (path === '/api/usage/imports?offset=100') return { success: true, data: [computer(100)], total: 101, message: '' };
        return { success: true, data: {}, message: '' };
      },
    },
  });

  // When the user imports their file, then the file goes as it is and every computer is listed.
  const { listUsageImports, uploadUsage } = load('api/usageTransfer.ts');
  assert.deepEqual(await uploadUsage(picked), result);
  assert.strictEqual(requests[0].options.body, picked);
  assert.deepEqual(await listUsageImports(), [...first, computer(100)]);
});

test('file actions stay visible and computer management appears only after an import', () => {
  for (const lang of ['en', 'zh']) {
    // Given a fresh ledger, then a partially imported file from another computer.
    const t = languages[lang];
    const load = loader({
      '@/i18n': { useT: () => t, useLang: () => lang },
      '@/api/client': {},
      '@/api/usageTransfer': { useRefreshUsage: () => async () => undefined },
    });
    const { UsageTransferControls } = load('components/usage-overview/UsageTransferControls.tsx');
    const { ImportedComputers } = load('components/usage-overview/ImportedComputers.tsx');
    const render = (computers) => renderToStaticMarkup(React.createElement(React.Fragment, null,
      React.createElement(UsageTransferControls),
      React.createElement(ImportedComputers, {
        computers, projects: [{ id: 'local-project', name: 'Local project' }],
      }),
    ));
    const empty = render([]);
    assert.match(empty, /type="file"/);
    assert.ok(empty.includes(t.usageOverview.transfer.exportFile));
    assert.ok(empty.includes(t.usageOverview.transfer.importFile));
    assert.ok(!empty.includes(t.usageOverview.transfer.computers));
    const partial = render([{
      computer_id: 'first-id', name: 'Studio workstation', requests: 9,
      first_bucket: null, last_bucket: null, exported_at: '2026-12-16T04:00:00Z',
      imported_at: '2026-12-16T04:00:00Z', complete: false,
      projects: [{ id: 'web', name: 'Website', project_id: null, scope_id: 'import:first:web' }],
    }]);
    assert.ok(partial.includes(t.usageOverview.transfer.computers));
    assert.ok(partial.includes(t.usageOverview.transfer.incompleteImport));
    assert.ok(partial.includes('Studio workstation'));
    assert.ok(partial.includes('Website'));
    assert.ok(partial.includes('Local project'));
    // The project picker is the shared select, as every other picker of the page.
    assert.doesNotMatch(partial, /<select\b/);
  }
});

test('the overview project picker shows unmatched imported projects by name and machine', () => {
  const t = languages.en;
  const asked = [];
  const imports = [{
    computer_id: '1'.repeat(64), name: 'Studio workstation', requests: 10, complete: true,
    first_bucket: null, last_bucket: null, exported_at: '2026-12-16T04:00:00Z',
    imported_at: '2026-12-16T04:00:00Z',
    projects: [
      { id: 'same-web', name: 'Website', project_id: null, scope_id: 'import:studio:web' },
      { id: 'remote-docs', name: 'Docs', project_id: 'local-docs', scope_id: 'local-docs' },
    ],
  }];
  imports.push({
    ...imports[0], computer_id: '2'.repeat(64), name: 'Field laptop',
    projects: [{ id: 'same-web', name: 'Website', project_id: null, scope_id: 'import:field:web' }],
  });
  let search = new URLSearchParams('project=import:studio:web');
  let change;
  const load = loader({
    'react-router-dom': {
      useSearchParams: () => [search, (update) => { search = update(search); }],
    },
    '@/i18n': { useT: () => t },
    '@/api/client': {},
    '@/api/projects': { useProjects: () => ({ data: { data: [
      { id: 'local-docs', name: 'Library' }, { id: 'same-web', name: 'Local website' },
    ] } }) },
    '@/api/usageTransfer': { useUsageImports: () => ({ data: imports }) },
    '@/components/usage-overview/UsageOverview': { UsageOverview: ({ controls, project, afterCharts }) => {
      asked.push(project);
      // The imported computers, below the charts: what changes when one of them does.
      change = React.Children.toArray(afterCharts.props.children).find((part) => part.props.onChange).props.onChange;
      return controls;
    } },
  });
  const { UsageOverviewPage } = load('pages/UsageOverviewPage.tsx');
  const html = renderToStaticMarkup(React.createElement(UsageOverviewPage));
  assert.ok(html.includes('Website (Studio workstation)'));
  assert.ok(html.includes('Website (Field laptop)'));
  assert.ok(html.includes('Local website'));
  assert.ok(html.includes('Library'));
  assert.ok(!html.includes('Docs (Studio workstation)'));
  assert.deepEqual(asked, ['import:studio:web']);
  change(imports[1], null);
  assert.equal(search.get('project'), 'import:studio:web');
  change(imports[0], { ...imports[0], projects: [{
    ...imports[0].projects[0], project_id: 'same-web', scope_id: 'same-web',
  }] });
  assert.equal(search.get('project'), 'same-web');
  renderToStaticMarkup(React.createElement(UsageOverviewPage));
  change(imports[0], null);
  assert.equal(search.get('project'), 'same-web', 'the other computer has the same source ID as the local project');
  search.set('project', 'import:studio:web');
  renderToStaticMarkup(React.createElement(UsageOverviewPage));
  change(imports[0], null);
  assert.equal(search.get('project'), null);
});

test('a row pressed goes into the history, so Back returns to all projects; the picker does not', () => {
  const history = [new URLSearchParams('harness=codex')];
  let page;
  const load = loader({
    'react-router-dom': routerOn(history),
    '@/i18n': { useT: () => languages.en },
    '@/api/client': {},
    '@/api/projects': { useProjects: () => ({ data: { data: [{ id: 'p-1', name: 'One' }, { id: 'p-2', name: 'Two' }] } }) },
    '@/api/usageTransfer': { useUsageImports: () => ({ data: [] }) },
    '@/components/usage-overview/UsageOverview': { UsageOverview: (props) => { page = props; return null; } },
  });
  const { UsageOverviewPage } = load('pages/UsageOverviewPage.tsx');
  const shown = () => {
    renderToStaticMarkup(React.createElement(UsageOverviewPage));
    const picker = page.controls.props;
    return { entries: history.length, project: page.project, picked: picker.value, pick: picker.onValueChange, press: page.onProject };
  };
  const state = () => { const { entries, project, picked } = shown(); return [entries, project, picked]; };

  assert.deepEqual(state(), [1, '', 'all']);
  shown().press('p-1');
  assert.deepEqual(state(), [2, 'p-1', 'p-1']);
  history.pop(); // Back
  assert.deepEqual(state(), [1, '', 'all']);
  shown().press('unassigned');
  assert.deepEqual(state(), [2, 'unassigned', 'unassigned']);

  // From one project to another and to all of them, the picker stays on the same entry.
  shown().pick('p-2');
  assert.deepEqual(state(), [2, 'p-2', 'p-2']);
  shown().pick('all');
  assert.deepEqual(state(), [2, '', 'all']);
  assert.ok(history.every((search) => search.get('harness') === 'codex'), 'the provider stays chosen');
});

test('the exported file keeps the service file name and archive errors have distinct translations', async () => {
  const t = languages.en;
  const blob = new Blob(['data'], { type: 'application/gzip' });
  let omittedHeader = '12001';
  class ApiHttpError extends Error {
    constructor(detail) {
      super(detail.message);
      this.detail = detail;
    }
  }
  const load = loader({
    '@tanstack/react-query': {},
    '@/api/client': {
      ApiHttpError, ApiConnectionError: class extends Error {},
      apiFetchFile: async (path) => {
        assert.equal(path, '/api/usage/export');
        return { blob, headers: new Headers({
          'Content-Disposition': "attachment; filename*=utf-8''aiteam-usage-%E7%94%B5%E8%84%91-2026-12-16.jsonl.gz",
          ...(omittedHeader === null ? {} : { 'X-Aiteam-Omitted-Requests': omittedHeader }),
        }) };
      },
    },
  });
  const { downloadUsage } = load('api/usageTransfer.ts');
  assert.deepEqual(await downloadUsage(), { blob, filename: 'aiteam-usage-电脑-2026-12-16.jsonl.gz', omittedRequests: 12001n });
  for (const [header, expected] of [[null, 0n], ['0', 0n], ['-12', 0n], ['9007199254740993', 9007199254740993n]]) {
    omittedHeader = header;
    assert.equal((await downloadUsage()).omittedRequests, expected);
  }
  const { transferReason } = load('components/usage-overview/TransferFeedback.tsx');
  const reasons = ['not_usage', 'incomplete', 'newer', 'older'].map((code) => (
    transferReason(new ApiHttpError({ code, message: 'Server diagnostic' }), t)
  ));
  assert.deepEqual(reasons, [
    'This is not a usage file.',
    'The file is incomplete or damaged. Export a new copy and try again.',
    'This file requires a newer version. Update this installation before importing.',
    'This file is older than the one already imported. No changes were made.',
  ]);
});


const IMPORTED_COMPUTER = {
  computer_id: '1'.repeat(64), name: 'Studio workstation', complete: true, requests: 5, projects: [],
  first_bucket: null, last_bucket: null, exported_at: '2026-12-16T04:00:00Z', imported_at: '2026-12-16T04:00:00Z',
};

/** The real header for machines that sync as given, with a computer imported; it renders at an address. */
async function headerFor(syncing) {
  let at = { pathname: '/', search: '' };
  const load = loader({
    'react-router-dom': {
      useLocation: () => at,
      useMatch: (pattern) => (pattern === '/projects/:projectId' && /^\/projects\/[^/]+$/.test(at.pathname) ? {} : null),
    },
    '@/api/sync': { useSyncNodes: () => ({ data: syncing }) },
    '@/api/usageTransfer': { useUsageImports: () => ({ data: [IMPORTED_COMPUTER] }) },
    '@/stores/nodeFilter': { useNodeFilter: () => ({ node: 'lab', setNode() {} }) },
    '@/components/layout/GlobalSearch': { GlobalSearch: () => null },
    '@/i18n': { useT: () => languages.en },
  });
  const { Header } = load('components/layout/Header.tsx');
  const header = (pathname, search = '') => {
    at = { pathname, search };
    return renderToStaticMarkup(React.createElement(Header));
  };
  // The picker is a chunk of its own, loaded the first time it is shown.
  header('/');
  await new Promise((done) => { setImmediate(done); });
  return header;
}

const USAGE_VIEWS = [['/usage/overview', ''], ['/projects/p-ink', '?tab=usage']];
const SESSION_VIEWS = [['/', ''], ['/workflows', ''], ['/projects/p-ink', '?tab=tasks']];

test('usage counts every machine together: its views offer no machine to pick, the other pages still do', async () => {
  const header = await headerFor({ role: 'center', node_id: 'desk', nodes: ['desk', 'lab'], center_url: '' });
  // Given machines that sync and a computer imported, when a usage view is open, then no machine can be picked there.
  for (const [pathname, search] of USAGE_VIEWS) {
    const html = header(pathname, search);
    assert.ok(!html.includes('data-ui="Select"') && !html.includes('Studio workstation'), pathname + search);
  }
  // On the other pages the picker of the sessions' machine is there as before, its choice kept.
  for (const [pathname, search] of SESSION_VIEWS) {
    const html = header(pathname, search);
    assert.match(html, /<span data-ui="Select" data-value="lab">/, pathname + search);
    assert.match(html, /<span data-ui="SelectItem" data-value="\*">All machines<\/span>/);
    assert.ok(['desk', 'lab'].every((node) => html.includes(`data-value="${node}">${node}</span>`)));
    assert.ok(!html.includes('Studio workstation'), 'an imported computer is no machine of the sessions');
  }
});

test('on an edge, every view keeps the way to the center; a usage view still offers no machine to pick', async () => {
  const t = languages.en;
  const header = await headerFor({ role: 'edge', node_id: 'lab', nodes: ['desk', 'lab'], center_url: 'http://center.test:8000/' });
  const link = `<a class="text-xs text-primary underline-offset-2 hover:underline" href="http://center.test:8000/" title="${t.sync.centerViewHint.replace(/'/g, '&#x27;')}" target="_blank" rel="noreferrer">${t.sync.centerView}</a>`;
  for (const [pathname, search] of USAGE_VIEWS) {
    const html = header(pathname, search);
    assert.ok(html.includes(link), pathname + search);
    assert.ok(!html.includes('data-ui="Select"'), pathname + search);
  }
  for (const [pathname, search] of SESSION_VIEWS) {
    const html = header(pathname, search);
    assert.ok(html.includes(link) && html.includes('<span data-ui="Select" data-value="lab">'), pathname + search);
  }
});

test('a usage view reads every machine and every imported computer: no request names an origin', async () => {
  const urls = [];
  const { useUsageSeries } = loader({
    '@tanstack/react-query': { useQuery: (options) => options },
    '@/api/client': { apiFetch: async (url) => { urls.push(url); return { data: null }; } },
  })('api/usageSeries.ts');
  for (const scope of [{ project: '', harness: '' }, { project: 'p-ink', harness: 'codex' }]) {
    await useUsageSeries('day', 365, 'model', scope).queryFn();
    await useUsageSeries('hour', 24, 'project', scope).queryFn();
  }
  assert.equal(urls.length, 8);
  assert.ok(urls.every((url) => !new URL(url, 'http://os').searchParams.has('origin')), urls.join('\n'));
  // The page and the project tab ask with no machine in their scope, whatever the header chose elsewhere.
  const { asked } = page();
  assert.ok(asked.length > 0 && asked.every(({ scope }) => !('node' in scope)), JSON.stringify(asked));
});

test('new transfer error codes are localized and unknown diagnostics stay out of the UI', () => {
  class ApiHttpError extends Error {
    constructor(detail) {
      super(detail.message);
      this.detail = detail;
    }
  }
  const load = loader({ '@/api/client': { ApiHttpError, ApiConnectionError: class extends Error {} } });
  const { transferReason } = load('components/usage-overview/TransferFeedback.tsx');
  const codes = ['duplicate_name', 'invalid_name', 'unknown_project', 'invalid', 'file_error', 'db_error', 'operation_failed'];
  for (const lang of ['zh', 'en']) {
    const t = languages[lang];
    const labels = codes.map((code) => transferReason(new ApiHttpError({ code, message: 'Backend text' }), t));
    const fallback = transferReason(new Error('未知服务错误'), t);
    assert.equal(new Set(labels).size, codes.length);
    assert.ok(!labels.includes('Backend text'));
    assert.ok(!fallback.includes('未知服务错误'));
    assert.equal(fallback, t.usageOverview.transfer.errors.unknown);
    assert.equal(transferReason(new ApiHttpError({ code: 'UNRECOGNIZED', message: '未知服务错误' }), t), fallback);
  }
});


function findElement(tree, matches) {
  if (!React.isValidElement(tree)) return undefined;
  if (matches(tree.props)) return tree;
  for (const child of React.Children.toArray(tree.props.children)) {
    const found = findElement(child, matches);
    if (found) return found;
  }
  return undefined;
}

test('successful download reports omitted requests only when at least one was omitted', async (context) => {
  const blob = new Blob(['data'], { type: 'application/gzip' });
  const link = { click: () => undefined, remove: () => undefined };
  globalThis.document = { body: { append: () => undefined }, createElement: () => link };
  globalThis.window = { setTimeout: (callback) => callback() };
  context.after(() => {
    delete globalThis.document;
    delete globalThis.window;
  });
  for (const lang of ['zh', 'en']) {
    const t = languages[lang];
    for (const [omittedRequests, displayed] of [[0n, ''], [1n, '1'], [12001n, '12,001'], [9007199254740993n, '9,007,199,254,740,993']]) {
      const notices = [];
      const load = loader({
        react: { ...React, useRef: (current) => ({ current }), useState: (initial) => [initial, (next) => {
          if (next?.text) notices.push(next.text);
        }] },
        '@/i18n': { useT: () => t },
        '@/api/client': {},
        '@/api/usageTransfer': {
          downloadUsage: async () => ({ blob, filename: 'aiteam-usage-computer.jsonl.gz', omittedRequests }),
          useRefreshUsage: () => undefined,
        },
      });
      const { UsageTransferControls } = load('components/usage-overview/UsageTransferControls.tsx');
      const exportFile = findElement(UsageTransferControls(), ({ children, onClick }) => (
        onClick && React.Children.toArray(children).includes(t.usageOverview.transfer.exportFile)
      ));
      await exportFile.props.onClick();
      const text = t.usageOverview.transfer;
      assert.deepEqual(notices, [omittedRequests ? `${text.downloadStarted} ${text.exportOmitted(displayed)}` : text.downloadStarted]);
      if (omittedRequests) {
        assert.match(notices[0], lang === 'zh' ? /来源/ : /source/);
        assert.ok(notices[0].includes(displayed));
      }
      assert.equal(link.download, 'aiteam-usage-computer.jsonl.gz');
    }
  }
});

test('assignment writes the source project ID and removal names the computer', async () => {
  const t = languages.en;
  const computer = {
    computer_id: '1'.repeat(64), name: 'Studio workstation', complete: true, requests: 5,
    projects: [{ id: 'same-web', name: 'Website', project_id: null, scope_id: 'import:studio:web' }],
    first_bucket: null, last_bucket: null, exported_at: '2026-12-16T04:00:00Z', imported_at: '2026-12-16T04:00:00Z',
  };
  const requests = [];
  const load = loader({
    react: { ...React, useState: (initial) => [initial, () => undefined] },
    '@/i18n': { useT: () => t },
    '@/api/client': {},
    '@/api/usageTransfer': {
      changeUsageImport: async (id, change) => {
        requests.push({ id, change });
        return { ...computer, projects: [{ ...computer.projects[0], project_id: 'local-target', scope_id: 'local-target' }] };
      },
      removeUsageImport: async (id) => { requests.push({ id }); return computer; },
      useRefreshUsage: () => async () => undefined,
    },
  });
  const { ImportedComputers } = load('components/usage-overview/ImportedComputers.tsx');
  const project = { id: 'local-target', name: 'Local project' };
  const row = findElement(ImportedComputers({ computers: [computer], projects: [project] }), ({ computer: item }) => item === computer);
  const renderedRow = row.type(row.props);
  const assignments = findElement(renderedRow, ({ entries }) => entries?.[0]?.id === 'same-web');
  // The shared select names the project it assigns on its trigger; choosing sends the change.
  const picker = findElement(assignments.type(assignments.props), (props) => typeof props.onValueChange === 'function');
  assert.ok(findElement(picker, (props) => props['aria-label'] === t.usageOverview.transfer.assignProject('Website')));
  await picker.props.onValueChange(project.id);
  const remove = findElement(renderedRow, ({ children, onClick }) => onClick && children === t.usageOverview.transfer.remove);
  await remove.props.onClick();
  assert.deepEqual(requests, [
    { id: computer.computer_id, change: { projects: { 'same-web': project.id } } },
    { id: computer.computer_id },
  ]);
});

test('the project legend localizes each imported scope independently of its source ID', () => {
  const computer = {
    computer_id: '1'.repeat(64), name: 'Studio workstation', complete: true, requests: 5,
    first_bucket: null, last_bucket: null, exported_at: '2026-12-16T04:00:00Z', imported_at: '2026-12-16T04:00:00Z',
    projects: [{ id: 'same-web', name: 'Website', project_id: null, scope_id: 'import:studio:web' }],
  };
  const secondComputer = {
    ...computer, computer_id: '2'.repeat(64), name: 'Field laptop',
    projects: [{ ...computer.projects[0], scope_id: 'import:field:web' }],
  };
  const groups = [
    { key: 'same-web', label: 'Local website', harness: null, color: 1, members: [] },
    { key: 'import:studio:web', label: 'Website（Studio workstation）', harness: null, color: 2, members: [] },
    { key: 'import:field:web', label: 'Website（Field laptop）', harness: null, color: 3, members: [] },
  ];
  const { html } = page({
    lang: 'en', split: 'project', imports: [computer, secondComputer],
    yearly: year([used({ 'same-web': value(1), 'import:studio:web': value(2), 'import:field:web': value(3) })],
      { group_by: 'project', groups }),
  });
  assert.ok(html.includes('Local website'));
  assert.ok(html.includes('Website (Studio workstation)'));
  assert.ok(html.includes('Website (Field laptop)'));
  assert.ok(!html.includes('Website（Studio workstation）'));
});
