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

/** The page module with its answers, the machines that sync, the machine filter, and the measure pressed. */
function page({
  lang = 'zh', yearly = year(WEEK), hourly = day({ 20: used({ 'codex:alpha': value(9) }) }), costs, amounts = {},
  nodes, node = null, imports = [], usageNode = null, error = null, measure = 'amount', split = 'model', recorded = null,
} = {}) {
  const t = languages[lang];
  const asked = [];
  const tips = [];
  const answers = { day: yearly, hour: hourly };
  const load = loader({
    react: { ...React, useState: (initial) => React.useState(({ amount: measure, model: split })[initial] ?? initial) },
    '@/i18n': { useT: () => t, useLang: () => lang },
    '@tanstack/react-query': { useQueryClient: () => ({}) },
    '@/api/client': {},
    '@/api/sync': { useSyncNodes: () => ({ data: nodes }) },
    '@/api/usageTransfer': { useUsageImports: () => ({ data: imports }) },
    '@/stores/nodeFilter': { useNodeFilter: (select) => select({ node, usageNode }) },
    '@/api/usageSeries': {
      ...loader({ '@tanstack/react-query': {}, '@/api/client': {} })('api/usageSeries.ts'),
      useUsageSeries: (grain, span, split, scope) => {
        asked.push({ grain, span, split, scope });
        const usage = answers[grain];
        const data = recorded ? recorded[grain] : { usage, amounts: amountsOf(usage, costs, amounts) };
        return { data, error, isPlaceholderData: false };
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

test('opens on the amount; Tokens opens on its output layer', () => {
  const pressed = (html, label) => [...html.match(new RegExp(`role="group" aria-label="${label}"[^>]*>(.*?)</div>`))[1]
    .matchAll(/aria-pressed="(\w+)"[^>]*>([^<]+)</g)].filter(([, on]) => on === 'true').map(([, , name]) => name);
  for (const lang of ['zh', 'en']) {
    const opened = page({ lang });
    const { text } = opened;
    assert.deepEqual(pressed(opened.html, text.measureLabel), [text.measureAmount]);
    assert.ok(opened.html.includes(text.heatmapMeta(text.amountName)));
    assert.ok(opened.html.includes(text.last7Meta('$1.00', '$7.00')), 'a dollar a day');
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

// ---------------------------------------------------------------- amounts

const ALPHA = 'codex:alpha';
const BETA = `${CC}:beta`;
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
      [text.amountName, '$7,596.31'], [text.amountName, '$7,596.31'],
    ], 'the day in the heatmap and its column');
    assert.deepEqual(ofToday[1].rows.slice(1).map(({ label, value: shown }) => [label, shown]),
      [['gamma', '$7,596.24'], ['beta', '$0.03'], ['alpha', '$0.04']]);
    assert.ok(html.includes(text.last7Meta('$1,085', '$7,596')));
    assert.match(html, /data-ui="TableCell"[^>]*>\$7,596\.24</);
    assert.ok(html.includes(text.amountBasis));
  }
});

test('requests without an amount leave a lower bound, and are named with how many', () => {
  const week = [used({ [ALPHA]: value(1) }), used({ [ALPHA]: value(1), 'codex:gamma': value(1) })];
  const groups = [MODELS[0], { key: 'codex:gamma', label: 'gamma', harness: 'codex', color: 3, members: [] }];
  const costs = (start, key) => (key === 'codex:gamma' ? [null] : ['5.000000000000', start === dayAt(364) ? 1 : 0]);
  for (const lang of ['zh', 'en']) {
    const { html, tips, t, text, load } = page({ lang, yearly: year(week, { groups }), costs });
    const { leftOutNote } = load('components/usage-overview/measures.ts');
    const gap = leftOutNote(t, [{ name: 'gamma', messages: 3 }, { name: 'alpha', messages: 1 }]);
    const [before, today] = [dayAt(363), dayAt(364)].map((date) => tips.filter(({ title }) => title.startsWith(date)));
    assert.deepEqual(before.map(({ rows, notes }) => [rows[0].value, notes]), [['$5.00', []], ['$5.00', []]]);
    assert.ok(today.every(({ rows, notes }) => rows[0].value === '≥ $5.00' && notes.includes(gap)), gap);
    assert.ok(!column(html, dayAt(363)).includes('△') && column(html, dayAt(364)).includes('△'));
    assert.ok(html.includes(text.last7Meta('≥ $1.43', '≥ $10')));
    assert.ok(prose(html).includes(text.leftOutChip('4')), 'beside the thirty days');
    // In the legend only what has no amount at all carries the mark.
    assert.match(prose(html), /gamma △/);
    assert.doesNotMatch(prose(html), /alpha △/);
    assert.ok(prose(html).includes(gap), 'and in the strip');
  }
});

test('a host with usage and no amount is said once and shows no $0', () => {
  const week = [used({ [BETA]: value(1) }), used({ [ALPHA]: value(1), [BETA]: value(1) })];
  for (const lang of ['zh', 'en']) {
    const { html, tips, text } = page({
      lang, yearly: year(week), costs: (_, key) => (key === BETA ? [null] : ['5.000000000000']),
      amounts: { unpriced_hosts: [CC] },
    });
    assert.equal(prose(html).split(text.hostsWithoutAmounts('Claude Code')).length - 1, 1);
    const [strip] = html.match(/<div class="space-y-1 rounded-lg border border-amber.*?<div class="grid/s);
    assert.ok(!strip.includes('beta'), 'not again by its models');
    const hostNote = lang === 'zh'
      ? 'Claude Code 有用量，暂时没有可用的金额'
      : 'Usage is recorded for Claude Code, but no amounts are available yet';
    assert.ok(prose(strip).includes(hostNote) && strip.includes(`title="${text.leftOutHint}"`));
    // A day of that host alone: there was usage, and no amount for it.
    assert.equal(attribute(cell(html, dayAt(363)), 'data-shade'), 'none');
    assert.match(html, new RegExp(`data-day="${dayAt(363)}"[^>]*></rect><path data-mark`));
    const alone = tips.filter(({ title }) => title.startsWith(dayAt(363)));
    assert.deepEqual(alone.map(({ rows }) => rows[0].value), [text.noAmount, text.noAmount]);
    assert.ok(prose(html).includes(text.usedWithoutAmount) && !prose(page({ lang }).html).includes(text.usedWithoutAmount));
    assert.match(html, new RegExp(`data-ui="TableCell"[^>]*>${text.noAmount}<`));
  }
});

test('usage without any amount yet points to the other measures instead of drawing nothing', () => {
  for (const lang of ['zh', 'en']) {
    const all = { lang, yearly: year([used({ [BETA]: value(1) })]), hourly: day({ 20: used({ [BETA]: value(1) }) }),
      costs: () => [null], amounts: { unpriced_hosts: [CC], catalog_version: null, catalog_versions: [] } };
    const { html, text } = page(all);
    assert.equal(prose(html).split(text.noAmounts).length - 1, 2, 'in place of both column charts');
    assert.ok(prose(html).includes(text.noAmountsHint) && prose(html).includes('beta △'));
    assert.ok(html.includes(`<p>${text.leftOutHint}</p>`), 'the reason is visible when the host has no amounts');
    assert.ok(html.includes(text.last7Meta('—', '—')));
    assert.doesNotMatch(prose(html), /\$\d/);
    const tokens = page({ ...all, measure: 'tokens' });
    assert.ok(!prose(tokens.html).includes(text.noAmounts) && tokens.html.includes('<g data-step'));
  }
});

test('partly priced Claude Code shows its amounts and explains the gap while Tokens counts both', () => {
  const missingModel = `${CC}:gamma`;
  const usedToday = used({ [BETA]: value(10), [missingModel]: value(20) });
  const groups = [MODELS[1], { key: missingModel, label: 'gamma', harness: CC, color: 3, members: [] }];
  const options = {
    yearly: year([usedToday], { groups }), hourly: day({ 20: usedToday }, { groups }),
    costs: (_, key) => key === BETA ? ['3.000000000000'] : [null],
    amounts: { catalog_version: null, catalog_versions: [{ harness: CC, version: 'claude-list' }] },
  };
  for (const lang of ['zh', 'en']) {
    const { html, text } = page({ ...options, lang });
    const pageText = prose(html);
    assert.ok(pageText.includes('≥ $3.00') && pageText.includes(text.amountBasis));
    assert.ok(pageText.includes(text.leftOut([text.leftOutItem('gamma', '3')])));
    const explanation = html.match(/title="([^"]+)"[^>]*>△ [^<]+<\/span>/)?.[1] ?? '';
    assert.match(explanation, lang === 'zh'
      ? /缺少对应价格.*原始记录缺少请求编号/
      : /no matching price.*original Claude Code transcript lacks a request ID/);
    assert.ok(!pageText.includes(text.hostsWithoutAmounts('Claude Code')));
    assert.match(pageText, /本机现用价格表为 Claude Code claude-list|This machine currently uses Claude Code claude-list/);

    const tokens = page({ ...options, lang, measure: 'tokens' });
    assert.ok(tokens.html.includes(text.last7Meta('4', '30')), 'Tokens still counts both models');
  }
});

test('history not priced yet says why, and how to fill it in', () => {
  for (const lang of ['zh', 'en']) {
    const codex = (costs) => prose(page({ lang, yearly: year([used({ [ALPHA]: value(1) }), used({ [ALPHA]: value(1) })]), costs }).html);
    const { text } = page({ lang });
    const said = (html) => html.split(text.leftOutHint).length - 1;
    assert.equal(said(codex(() => [null])), 2, 'in the strip as well as in the tip of the thirty days');
    assert.equal(said(codex((start) => [start === dayAt(364) ? '1.000000000000' : null])), 1);
    assert.match(text.leftOutHint, /aiteam usage backfill --apply/);
    assert.match(text.leftOutHint, /Codex/);
    assert.match(text.leftOutHint, /原始记录|transcript/);
  }
});

test('days without usage cost nothing, which is not the same as no amount', () => {
  const { html, tips, text } = page({ yearly: year([used({ [ALPHA]: value(1) }), ...Array.from({ length: 7 }, () => ({}))]) });
  assert.ok(html.includes(text.last7Meta('$0', '$0')));
  assert.equal(attribute(cell(html, dayAt(364)), 'data-shade'), '0');
  assert.deepEqual(tips.find(({ title }) => title === dayAt(364)), { title: dayAt(364), rows: [], notes: [text.stepNothing] });
  assert.ok(!html.includes('△</text>') && !html.includes('data-mark'));
});

test('usage nobody metered is no zero, in any measure, and the day is not said to be without use', () => {
  const figures = (html) => [...html.matchAll(/class="text-2xl[^>]*>([^<]*)</g)].map(([, figure]) => figure);
  for (const lang of ['zh', 'en']) {
    for (const measure of ['amount', 'tokens', 'messages']) {
      const zero = { amount: '$0', tokens: '0', messages: '0' }[measure];
      for (const project of ['unmetered', 'silent']) {
        const { html, text } = page({ lang, measure, recorded: RECORDED[project] });
        const said = `${lang} ${measure} ${project}`;
        assert.deepEqual(figures(html).slice(0, 3), ['—', '—', '—'], `${said}: amount, messages and output of thirty days`);
        assert.ok(html.includes(text.last7Meta('—', '—')), said);
        assert.ok(prose(html).includes(text.unmeteredDay) && !prose(html).includes(text.emptyDay), said);
        assert.ok(prose(html).includes(text.unmeteredDayHint('11-06 09:00')), said);
      }
      const { html, text } = page({ lang, measure, recorded: RECORDED.idle });
      assert.deepEqual(figures(html).slice(0, 3), ['$0', '0', '0']);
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

test('the strip says how many requests are still being priced', () => {
  for (const lang of ['zh', 'en']) {
    const { html, text } = page({ lang, amounts: { pending_requests: 12_300 } });
    assert.ok(prose(html).includes(text.pendingAmounts('12,300')));
    assert.ok(!prose(page({ lang }).html).includes(text.pendingAmounts('0')));
  }
});

test('first-price notes distinguish both hosts on one computer in either language', () => {
  const origin = 'desk';
  const first_catalogs = [
    { origin, harness: 'codex', version: 'catalog-a', in_use_from: '2026-12-11T05:19:19-08:00' },
    { origin, harness: CC, version: 'catalog-b', in_use_from: '2026-12-12T05:19:19-08:00' },
  ];
  const nodes = { role: 'center', node_id: origin, nodes: [origin, 'lab'], center_url: '' };
  const historicalUse = used({ [ALPHA]: value(1), [BETA]: value(2) });
  const yearly = year([historicalUse, ...Array.from({ length: 6 }, () => ({}))]);
  const hourly = day();
  const catalog_versions = [
    { harness: 'codex', version: 'catalog-a-current' }, { harness: CC, version: 'catalog-b-current' },
  ];
  const recorded = {
    day: { usage: yearly, amounts: amountsOf(yearly, undefined, {
      first_catalogs, catalog_version: 'catalog-a-current', catalog_versions,
    }) },
    hour: { usage: hourly, amounts: amountsOf(hourly, undefined, { catalog_version: null, catalog_versions: [] }) },
  };
  for (const [lang, codex, claude] of [
    ['zh', 'Codex 在 2026-12-11 之前的金额按 catalog-a', 'Claude Code 在 2026-12-12 之前的金额按 catalog-b'],
    ['en', 'For Codex, amounts before 2026-12-11 use price list catalog-a', 'For Claude Code, amounts before 2026-12-12 use price list catalog-b'],
  ]) {
    const options = { lang, recorded };
    const single = prose(page(options).html);
    assert.ok(single.includes(codex) && single.includes(claude), `${lang} on one computer`);
    assert.match(single, /官方公布的生效日|published effective date/);
    assert.match(single, /没有历史单价|no historical rate/);
    assert.ok(!single.includes('desk · '));
    const multiple = prose(page({ ...options, nodes }).html);
    const device = (host) => host.replace(/Codex|Claude Code/, (name) => `desk · ${name}`);
    assert.ok(multiple.includes(device(codex)) && multiple.includes(device(claude)), `${lang} with multiple computers`);
  }
});

test('a first-price note without a host is Codex regardless of its version name', () => {
  const first = { origin: 'desk', version: 'anthropic-catalog', in_use_from: '2026-12-11T05:19:19-08:00' };
  const { html } = page({ lang: 'en', amounts: { first_catalogs: [first] } });
  assert.ok(prose(html).includes('For Codex, amounts before 2026-12-11 use price list anthropic-catalog'));
});

test('the amount tooltip names current local price lists for both hosts', () => {
  const bothHosts = used({ [ALPHA]: value(1), [BETA]: value(1) });
  const yearly = year([bothHosts]);
  const hourly = day({ 20: bothHosts });
  const amounts = {
    catalog_version: 'local-a',
    catalog_versions: [
      { harness: 'codex', version: 'local-a' },
      { harness: CC, version: 'local-b' },
    ],
  };
  for (const [lang, current] of [
    ['zh', '本机现用价格表为 Codex local-a、Claude Code local-b'],
    ['en', 'This machine currently uses Codex local-a, Claude Code local-b'],
  ]) {
    const pageText = prose(page({ lang, yearly, hourly, amounts }).html);
    assert.ok(pageText.includes(current), lang);
    assert.ok(!pageText.includes('amounts before') && !pageText.includes('之前的金额'), 'there are no historical notices');
  }
});

test('amounts settled on another machine come without a price list of this one', () => {
  const syncing = { role: 'center', node_id: 'desk', nodes: ['desk', 'lab'], center_url: '' };
  for (const lang of ['zh', 'en']) {
    const theirs = page({ lang, recorded: RECORDED.edge, nodes: syncing });
    assert.ok(theirs.html.includes(theirs.text.last7Meta('$0.43', '$3.00')));
    assert.ok(!theirs.html.includes('openai-'));
    assert.doesNotMatch(prose(theirs.html), /本机现用价格表|This machine currently uses/);
    const ours = page({ lang });
    assert.match(prose(ours.html), /本机现用价格表为 Codex list-2|This machine currently uses Codex list-2/,
      'an older service names only the Codex list in the amount tooltip');
  }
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
  assert.equal(rows[0].value, '≥ $2.50');
  assert.deepEqual(notes, [t.usageOverview.leftOut([t.usageOverview.leftOutItem('beta', '1')])]);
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

test('the heatmap tells five kinds of day apart', () => {
  const alpha = { 'codex:alpha': value(10) };
  for (const lang of ['zh', 'en']) {
    const { html, tips, text } = page({ lang, measure: 'tokens', yearly: year([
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
  const { html } = page({ measure: 'tokens', yearly: year(week) });
  const stub = column(html, dayAt(360));
  assert.match(stub, /data-known="none"/);
  assert.match(stub, /url\(#hatch/);
  assert.doesNotMatch(stub, /--usage-series/);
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
    assert.equal(fresh.html.split('>—<').length - 1, 5, 'no number is made up');
    assert.ok(!fresh.html.includes(text.coverageTitle));
    assert.ok(cellsOf(fresh.html).every((tag) => attribute(tag, 'data-state') === 'no_record'));

    const project = page(empty).render('p-1');
    const says = (html, title) => html.includes(`>${title}<`);
    assert.ok(says(project, text.emptyProject) && !says(project, text.emptyFresh));
    const machine = page({ ...empty, node: 'desk' }).html;
    assert.ok(says(machine, text.emptyScope) && !says(machine, text.emptyFresh));

    const quiet = page({ lang, hourly: day() });
    assert.ok(says(quiet.html, text.emptyDay) && says(quiet.html, text.emptyDayHint('12-15 21:45')));
    assert.ok(!says(quiet.html, text.emptyFresh) && quiet.html.includes(text.last7Meta('$1.00', '$7.00')));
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
  assert.equal(html.split(said).length - 1, 3, 'on the amount, on messages and on output tokens');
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
    '@/api/client': { apiFetch: async (url) => { urls.push(url); return { data: url.split('?')[0] }; } },
  })('api/usageSeries.ts');
  const whole = useUsageSeries('day', 365, 'model', { project: '', node: null });
  const before = useUsageSeries('hour', 24, 'project', { project: 'p 1', node: '' });
  // The usage and its amounts are one answer, so a new split never shows one without the other.
  assert.deepEqual(await whole.queryFn(), { usage: '/api/usage/series', amounts: '/api/pricing/usage-series' });
  await before.queryFn();
  assert.deepEqual(urls, [
    '/api/usage/series?grain=day&span=365&group_by=model&project_id=',
    '/api/pricing/usage-series?grain=day&span=365&group_by=model&project_id=',
    '/api/usage/series?grain=hour&span=24&group_by=project&project_id=p+1&origin=',
    '/api/pricing/usage-series?grain=hour&span=24&group_by=project&project_id=p+1&origin=',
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

test('usage file transfer uploads the original file, pages imports, and preserves empty device scope', async () => {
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

  // When the user imports their file and then filters to the local computer.
  const { listUsageImports, uploadUsage } = load('api/usageTransfer.ts');
  assert.deepEqual(await uploadUsage(picked), result);
  assert.strictEqual(requests[0].options.body, picked);
  assert.deepEqual(await listUsageImports(), [...first, computer(100)]);
  const { useUsageSeries } = load('api/usageSeries.ts');
  requests.length = 0;
  await useUsageSeries('day', 365, 'model', { project: '', node: '' }).queryFn();

  // Then both amounts and usage keep the empty origin as an explicit filter.
  const origins = requests.map(({ path }) => new URL(path, 'https://example.test').searchParams.get('origin'));
  assert.deepEqual(origins, ['', '']);
});

test('an imported computer adds a device split without multi-machine sync', () => {
  // Given usage from an imported computer on a standalone service.
  const imports = [{
    computer_id: 'other-machine', name: 'Studio workstation', projects: [], complete: true,
    requests: 3, first_bucket: '2026-12-16T00:00:00Z', last_bucket: '2026-12-16T00:00:00Z',
    exported_at: '2026-12-16T04:00:00Z', imported_at: '2026-12-16T04:00:00Z',
  }];
  const local = { role: 'standalone', node_id: '', nodes: [], center_url: '' };
  const importedOrigin = 'import:other-machine';
  const state = page({ lang: 'en', nodes: local, imports, usageNode: importedOrigin });

  // Then the device split becomes available and both charts ask for that origin.
  assert.ok(state.html.includes('By device'));
  assert.deepEqual(state.asked.map(({ scope }) => scope.node), [importedOrigin, importedOrigin]);
  const gone = page({ lang: 'en', nodes: local, imports: [], usageNode: importedOrigin });
  assert.ok(!gone.html.includes('By device'));
  assert.deepEqual(gone.asked.map(({ scope }) => scope.node), [null, null]);
});

test('file actions stay visible and computer management appears only after an import', () => {
  for (const lang of ['en', 'zh']) {
    // Given a fresh ledger, then a partially imported file from another computer.
    const t = languages[lang];
    const load = loader({
      '@/i18n': { useT: () => t, useLang: () => lang },
      '@/api/client': {},
      '@/api/usageTransfer': { useRefreshUsageTransfer: () => async () => undefined },
      '@/stores/nodeFilter': { useNodeFilter: Object.assign(() => {}, { getState: () => ({}) }) },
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
      Link: ({ children }) => children,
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
      change = afterCharts.props.onChange;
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


test('the header offers imported devices and an explicit standalone local choice only in usage views', () => {
  const t = languages.en;
  const nodes = { role: 'standalone', node_id: '', nodes: [], center_url: '' };
  const computer = {
    computer_id: '1'.repeat(64), name: 'Studio workstation', complete: true, requests: 5, projects: [],
    first_bucket: null, last_bucket: null, exported_at: '2026-12-16T04:00:00Z', imported_at: '2026-12-16T04:00:00Z',
  };
  const load = loader({
    '@/api/sync': { useSyncNodes: () => ({ data: nodes }) },
    '@/api/usageTransfer': { useUsageImports: () => ({ data: [computer] }) },
    '@/stores/nodeFilter': { useNodeFilter: () => ({ node: null, usageNode: '' }) },
    '@/i18n': { useT: () => t },
  });
  const { NodeFilter } = load('components/sync/NodeFilter.tsx');
  const render = (usageView) => renderToStaticMarkup(React.createElement(NodeFilter, { usageView }));
  const usage = render(true);
  assert.match(usage, /<option value="\*"[^>]*>All (?:machines|devices)<\/option>/);
  assert.match(usage, /<option value="" selected="">This machine<\/option>/);
  assert.ok(usage.includes('Studio workstation'));
  assert.ok(!render(false).includes('<select'));
});

test('first-price notes name the imported computer rather than its internal origin', () => {
  const computer = {
    computer_id: 'd'.repeat(64), name: 'Studio workstation', complete: true, requests: 16, projects: [],
    first_bucket: '2026-12-13T04:00:00Z', last_bucket: '2026-12-16T04:00:00Z',
    exported_at: '2026-12-16T04:00:00Z', imported_at: '2026-12-16T04:00:00Z',
  };
  const imported = {
    origin: 'import:' + computer.computer_id, harness: CC, version: 'studio-rate-list', in_use_from: '2026-12-15T18:30:00-08:00',
  };
  const local = { origin: '', version: 'local-rate-list', in_use_from: '2026-12-14T18:30:00-08:00' };
  const { html } = page({
    lang: 'en', imports: [computer], amounts: { first_catalogs: [local, imported] },
  });
  assert.ok(html.includes('For Studio workstation · Claude Code, amounts before 2026-12-15 use price list studio-rate-list'));
  assert.ok(html.includes('For This machine · Codex, amounts before 2026-12-14 use price list local-rate-list'));
  assert.ok(!html.includes(imported.origin));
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
          useRefreshUsageTransfer: () => undefined,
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

test('assignment writes the source project ID and removal retains the session device selection', async () => {
  const t = languages.en;
  const computer = {
    computer_id: '1'.repeat(64), name: 'Studio workstation', complete: true, requests: 5,
    projects: [{ id: 'same-web', name: 'Website', project_id: null, scope_id: 'import:studio:web' }],
    first_bucket: null, last_bucket: null, exported_at: '2026-12-16T04:00:00Z', imported_at: '2026-12-16T04:00:00Z',
  };
  const origin = 'import:' + computer.computer_id;
  const state = { node: 'synced-machine', usageNode: origin };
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
      useRefreshUsageTransfer: () => async () => undefined,
    },
    '@/stores/nodeFilter': {
      useNodeFilter: { getState: () => ({
        ...state, setUsageNode: (node) => { state.usageNode = node; },
        setNode: (node) => { state.node = node; state.usageNode = null; },
      }) },
    },
  });
  const { ImportedComputers } = load('components/usage-overview/ImportedComputers.tsx');
  const project = { id: 'local-target', name: 'Local project' };
  const row = findElement(ImportedComputers({ computers: [computer], projects: [project] }), ({ computer: item }) => item === computer);
  const renderedRow = row.type(row.props);
  const assignments = findElement(renderedRow, ({ entries }) => entries?.[0]?.id === 'same-web');
  const select = findElement(assignments.type(assignments.props), (props) => props['aria-label'] === t.usageOverview.transfer.assignProject('Website'));
  await select.props.onChange({ target: { value: project.id } });
  const remove = findElement(renderedRow, ({ children, onClick }) => onClick && children === t.usageOverview.transfer.remove);
  await remove.props.onClick();
  assert.deepEqual(requests, [
    { id: computer.computer_id, change: { projects: { 'same-web': project.id } } },
    { id: computer.computer_id },
  ]);
  assert.deepEqual(state, { node: 'synced-machine', usageNode: null });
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
