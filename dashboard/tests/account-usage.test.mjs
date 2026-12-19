import assert from 'node:assert/strict';
import { readFileSync, existsSync } from 'node:fs';
import { createRequire } from 'node:module';
import { resolve, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { test } from 'node:test';

const require = createRequire(import.meta.url);
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');
const ts = require('typescript');
const SRC = fileURLToPath(new URL('../src/', import.meta.url));
const KEY = 'a'.repeat(64);
const account = { account_key: KEY, label: 'Work account', created_at: '2026-09-14T09:00:00Z' };
const start = { snapshot_id: 'start', account_key: KEY, limit_id: 'weekly', used_percent: '10',
  window_duration_ms: 604800000, resets_at: '2026-09-20T00:00:00Z',
  observed_at: '2026-09-14T10:00:00Z', source: 'codex_app_server' };
const end = { ...start, snapshot_id: 'end', used_percent: '12', observed_at: '2026-09-14T11:00:00Z' };
const pricingPlanEstimate = { account_key: KEY, limit_id: 'codex', window_duration_ms: 604800000,
  resets_at: start.resets_at, observed_at: end.observed_at, used_percent: 12,
  estimated_total_usd: '1234.56', delta_usd: '12.3456', delta_used_percent: 1,
  start_snapshot_id: start.snapshot_id, end_snapshot_id: end.snapshot_id,
  interval_start: start.observed_at, status: 'estimated', source: 'codex_local_logs', priced_request_count: 12,
  pricing_mode: 'standard_equivalent', reason_code: null, price_catalogs: [{ version: 'test-v1',
    catalog_sha256: 'b'.repeat(64), in_use_from: start.observed_at, request_count: 12 }] };
// Production-shaped plan rows; tests/unit/test_dashboard_fixture_contract.py validates each one.
const planFixtures = JSON.parse(readFileSync(new URL('./fixtures/pricing-plan-estimates.json', import.meta.url), 'utf8'));
const monitorState = { account_key: KEY, settings: { enabled: false, interval_ms: 300000 }, revision: 0,
  status: 'disabled', runtime_running: false, last_started_at: null, last_finished_at: null,
  next_run_at: null, last_error: null };

function harness(overrides = {}) {
  const cache = new Map();
  const slots = new Map();
  const hookIndexes = new Map();
  let activePath = '';
  let translations;
  const calls = [];
  const queries = [];
  const mutations = [];
  const invalidations = [];
  const detailReads = [];
  const state = { accounts: [account], detail: { account, pricing_plan_estimates: [pricingPlanEstimate] },
    monitor: structuredClone(monitorState), cachedMonitor: undefined, ...overrides };
  function useSlot(initial) {
    const path = activePath;
    const index = hookIndexes.get(path) || 0;
    hookIndexes.set(path, index + 1);
    const values = slots.get(path) || [];
    if (!(index in values)) values[index] = typeof initial === 'function' ? initial() : initial;
    slots.set(path, values);
    return [values[index], (next) => { values[index] = typeof next === 'function' ? next(values[index]) : next; }];
  }
  const hooks = {
    useQueryClient: () => ({ invalidateQueries: async (query) => {
      invalidations.push(query);
      if (state.invalidationWait) await state.invalidationWait;
      if (state.resetDetail && query.queryKey[2] === 'plan') state.detail = state.resetDetail;
    },
      getQueryData: (key) => key.length === 1 ? state.cachedAccounts : state.cachedMonitor,
      setQueryData: (key, data) => {
        const slot = key.length === 1 ? 'cachedAccounts' : 'cachedMonitor';
        state[slot] = typeof data === 'function' ? data(state[slot]) : data;
      } }),
    useQuery: (options) => {
      queries.push(options);
      if (options.queryKey[1] === 'pricing-auto-update') {
        return { data: state.autoUpdate, error: state.autoUpdateError, isError: Boolean(state.autoUpdateError) };
      }
      return {};
    },
    useMutation: (options) => { mutations.push(options); return options; },
  };
  const emptyMutation = { isPending: false, isError: false, isSuccess: false };
  const apiMock = {
    usePricingAccounts: () => ({ data: { accounts: state.accounts, current_account_key: state.currentAccountKey ?? null }, error: state.connectionError, isError: Boolean(state.connectionError), isLoading: false, isFetching: false }),
    useCapturePricingAccount: () => ({ ...emptyMutation, mutate: (_input, options) => {
      calls.push({ capture: true }); options.onSuccess({ account });
    } }),
    useLabelPricingAccount: () => ({ ...emptyMutation, mutateAsync: async (input) => {
      calls.push(input);
      if (state.labelError) throw new Error(state.labelError);
      return { ...account, label: input.label };
    } }),
    usePricingMonitor: () => ({ data: state.monitor, isError: false, isLoading: false }),
    useUpdatePricingMonitor: () => ({ ...emptyMutation, mutateAsync: async (input) => {
      calls.push({ monitor: input });
      if (state.monitorError) throw new Error(state.monitorError);
      if (input.settings.interval_ms !== undefined && (!Number.isInteger(input.settings.interval_ms)
        || input.settings.interval_ms < 30000 || input.settings.interval_ms > 1800000)) {
        throw new Error('采样周期超出请求范围');
      }
      const settings = { enabled: input.settings.enabled,
        interval_ms: input.settings.interval_ms ?? state.monitor.settings.interval_ms };
      state.monitor = { ...state.monitor, settings, revision: state.monitor.revision + 1,
        status: input.settings.enabled ? 'waiting' : 'disabled' };
      return state.monitor;
    } }),
  };
  const mocks = {
    react: { ...React, useState: useSlot, useRef: (initial) => useSlot({ current: initial })[0],
      useReducer: (reducer, initial, init) => {
        const [value, setValue] = useSlot(() => init ? init(initial) : initial);
        return [value, (action) => setValue((previous) => reducer(previous, action))];
      } },
    'lucide-react': { RefreshCw: () => null, ScanLine: () => null },
    'react-router-dom': { Link: ({ to, children }) => React.createElement('a', { href: to }, children) },
    '@tanstack/react-query': hooks,
    '@/i18n': { useT: () => translations },
    '@/api/accountUsage': apiMock,
    '@/api/usageTransfer': { useUsageImports: () => ({ data: state.imports }) },
    '@/api/pricingPlanUsage': {
      usePricingPlanCapacity: (key) => {
        detailReads.push(key);
        return { data: state.detail, isLoading: false, isError: false, isFetching: false };
      },
      useResetPricingPlanAnchor: (key) => {
        const mutation = load('api/pricingPlanUsage.ts').useResetPricingPlanAnchor(key);
        return { ...emptyMutation, mutateAsync: async (input) => {
          const result = await mutation.mutationFn(input);
          await mutation.onSuccess(result);
          return result;
        } };
      },
    },
    '@/api/client': { apiFetch: async (path, options) => {
      calls.push({ path, options });
      if (path === '/api/pricing/auto-update') {
        assert.equal(options, undefined, 'the price status only uses GET');
        return { success: true, data: state.autoUpdate };
      }
      if (path.endsWith('/plan-anchor/reset')) {
        if (state.resetWait) await state.resetWait;
        if (state.resetError) throw new Error(state.resetError);
        return { success: true, data: state.resetResult ?? {} };
      }
      return { success: true, data: path.endsWith('/monitor') ? state.monitor : {} };
    } },
    '@/components/ui/button': { Button: ({ children, ...props }) => React.createElement('button', props, children) },
    '@/components/ui/input': { Input: (props) => React.createElement('input', props) },
    '@/components/ui/dialog': {
      Dialog: ({ open, children }) => (open ? React.createElement('div', null, children) : null),
      // Where the focus starts is a marker holding the same ref as the element it starts on.
      DialogContent: ({ children, initialFocus }) => React.createElement('div', { role: 'dialog' },
        initialFocus ? React.createElement('i', { hidden: true, 'data-initial-focus': true, ref: initialFocus }) : null, children),
      DialogHeader: ({ children }) => React.createElement('div', null, children),
      DialogFooter: ({ children }) => React.createElement('div', null, children),
      DialogTitle: ({ children }) => React.createElement('h2', null, children),
      DialogDescription: ({ children }) => React.createElement('p', null, children),
    },
  };
  function load(path) {
    let absolute = path.startsWith('@/') ? resolve(SRC, path.slice(2)) : resolve(SRC, path);
    absolute = ['', '.ts', '.tsx', '/index.ts'].map((suffix) => absolute + suffix).find(existsSync);
    assert.ok(absolute, path);
    if (cache.has(absolute)) return cache.get(absolute).exports;
    const module = { exports: {} };
    cache.set(absolute, module);
    const output = ts.transpileModule(readFileSync(absolute, 'utf8'), {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
    }).outputText;
    new Function('require', 'module', 'exports', output)((name) => {
      if (name in mocks) return mocks[name];
      if (name.startsWith('@/')) return load(name);
      if (name.startsWith('.')) {
        const target = resolve(dirname(absolute), name);
        const alias = '@/' + target.slice(SRC.length);
        return alias in mocks ? mocks[alias] : load(target);
      }
      return require(name);
    }, module, module.exports);
    return module.exports;
  }
  function expand(element, path = 'root') {
    if (element == null || typeof element !== 'object') return element;
    if (Array.isArray(element)) return element.map((child, index) => expand(child, `${path}/${child?.key ?? index}`));
    if (typeof element.type === 'function') {
      activePath = path; hookIndexes.set(path, 0);
      return expand(element.type(element.props), `${path}/body`);
    }
    const children = React.Children.toArray(element.props.children);
    const props = { ...element.props, key: element.key };
    delete props.children;
    return React.createElement(element.type, props,
      ...children.map((child, index) => expand(child, `${path}/${child?.key ?? index}`)));
  }
  translations = state.lang === 'en' ? load('i18n/en.ts').en : load('i18n/zh.ts').zh;
  const page = load('pages/AccountUsagePage.tsx').AccountUsagePage;
  return { load, state, calls, queries, mutations, invalidations, detailReads, t: translations.accountUsage,
    render: () => expand(React.createElement(page)), html: () => renderToStaticMarkup(expand(React.createElement(page))) };
}

function nodes(tree, predicate) {
  const result = [];
  function visit(node) {
    if (node == null || typeof node !== 'object') return;
    if (Array.isArray(node)) { node.forEach(visit); return; }
    if (predicate(node)) result.push(node);
    React.Children.forEach(node.props.children, visit);
  }
  visit(tree);
  return result;
}

/** The reset asks first: the confirm button of its dialog. */
function confirmButton(h) {
  const dialog = nodes(h.render(), (node) => node.props?.role === 'dialog')[0];
  assert.ok(dialog, 'the reset asks before it writes');
  return nodes(dialog, (node) => node.type === 'button' && node.props.variant === 'destructive')[0];
}
async function confirmReset(h, trigger) {
  await trigger.props.onClick();
  return confirmButton(h).props.onClick();
}

function currentPricingPlan(changes = {}) {
  const now = Date.now();
  return { ...pricingPlanEstimate, observed_at: new Date(now - 60000).toISOString(),
    interval_start: new Date(now - 120000).toISOString(),
    resets_at: new Date(now + 3600000).toISOString(), ...changes };
}

function planDetail(estimates) {
  return { account, pricing_plan_estimates: estimates };
}

test('empty account page has a real capture action without fabricated quota or OAuth', () => {
  const h = harness({ accounts: [], detail: undefined });
  const html = h.html();
  assert.ok(html.includes(h.t.noAccounts));
  assert.ok(!html.includes('0%'));
  const capture = nodes(h.render(), (node) => node.type === 'button').at(-1);
  capture.props.onClick();
  assert.deepEqual(h.calls, [{ capture: true }]);
});

test('plan page shows standard API-equivalent dollars and usage without Token or import forms', () => {
  const h = harness({ detail: { account, pricing_plan_estimates: [pricingPlanEstimate] } });
  const tree = h.render();
  const html = renderToStaticMarkup(tree);
  const articles = nodes(tree, (node) => node.type === 'article');
  assert.equal(articles.length, 1);
  const labels = nodes(articles[0], (node) => node.type === 'dt').map((node) => node.props.children);
  assert.deepEqual(labels, [h.t.planDollarCapacity, h.t.planUsed]);
  assert.ok(html.includes('$1,234.56'));
  assert.ok(!html.includes('12.3M'));
  assert.ok(!html.includes('Token'));
  assert.ok(html.includes('12%'));
  assert.ok(html.includes(h.t.planApiEquivalent));
  assert.equal(nodes(tree, (node) => node.type === 'textarea' || (node.type === 'input' && node.props.type === 'file')).length, 0);
  const settings = nodes(tree, (node) => node.type === 'details')[0];
  assert.ok(settings);
  assert.ok(!settings.props.open);
  assert.ok(html.includes(h.t.accountSettings));
});

// The amount carries one neutral basis note. Tier composition (logged, assumed or
// launch-requested counts) stays in the API for our records and is never shown.
const amountCell = (h) => nodes(nodes(h.render(), (node) => node.type === 'article')[0], (node) => node.type === 'dd')[0];
const amountNotes = (cell) => nodes(cell, (node) => node.type === 'p').map((node) => renderToStaticMarkup(node).replace(/<[^>]+>/g, ''));
const TIER_WORDING = { zh: /档位|标准|Fast|启动参数|按日志|次按/, en: /tier|standard|fast|launch|requests/i };

test('every displayed amount carries only the neutral API-equivalent note, never its tier composition', () => {
  const shown = { shown_standard: '$1,234.56', shown_logged_tier: '$2,469.12', shown_logged_tier_assumed: '$1,325.71',
    shown_launch_requested: '$2,651.42', shown_launch_requested_assumed: '$2,651.42', shown_cycle_incomplete: '$2,651.42',
    shown_unattributed: '$1,234.56', standard_review: '$1,234.56', cycle_incomplete_review: '$82.30' };
  for (const lang of ['zh', 'en']) {
    for (const [name, amount] of Object.entries(shown)) {
      const h = harness({ lang, detail: planDetail([planFixtures[name]]) });
      const cell = amountCell(h);
      const html = renderToStaticMarkup(cell);
      assert.ok(html.includes(amount), `${lang} ${name}`);
      assert.deepEqual(amountNotes(cell), [h.t.planApiEquivalent], `${lang} ${name}`);
      assert.ok(!TIER_WORDING[lang].test(html.replace(/<[^>]+>/g, ' ')), `${lang} ${name}: ${html}`);
      // Server totals are shown as sent; no client-side Fast doubling.
      for (const doubled of ['$4,938.24', '$5,302.84']) assert.ok(!html.includes(doubled));
    }
  }
});

test('without an amount the card says why, shows no dollars and no pricing note', () => {
  const labels = { hidden_collecting: 'planCollecting', hidden_unavailable: 'planUnavailable', hidden_expired: 'planExpired',
    hidden_reading: 'planUsageIncomplete', hidden_unpriced_yet: 'planUsageIncomplete', hidden_unchecked: 'planUsageIncomplete', hidden_no_local_usage: 'planLocalUsageUnavailable',
    hidden_no_price_list: 'planPriceListUnavailable', hidden_unpriced_only: 'planNoPrice' };
  for (const lang of ['zh', 'en']) {
    for (const [name, label] of Object.entries(labels)) {
      const h = harness({ lang, detail: planDetail([planFixtures[name]]) });
      const cell = amountCell(h);
      const html = renderToStaticMarkup(cell);
      assert.ok(!h.html().includes('$'), `${lang} ${name}`);
      assert.ok(html.includes(h.t[label]), `${lang} ${name}`);
      assert.deepEqual(amountNotes(cell), [], `${lang} ${name}`);
    }
  }
});

const cardNote = (h, id) => nodes(h.render(), (node) => node.props?.['data-testid'] === id).map(textOf);

test('usage that is not complete is told as incomplete data with what is left to read, never as an amount', () => {
  for (const lang of ['zh', 'en']) {
    const reading = harness({ lang, detail: planDetail([planFixtures.hidden_reading]) });
    const [note] = cardNote(reading, 'usage-incomplete');
    assert.equal(note, reading.t.planUsageIncompleteNote(3, 120400000));
    assert.ok(note.includes('3') && note.includes('120.4 MB'), lang);
    assert.ok(reading.html().includes('12%'));  // the observed percentage stays
    const unpriced = harness({ lang, detail: planDetail([planFixtures.hidden_unpriced_yet]) });
    assert.deepEqual(cardNote(unpriced, 'usage-incomplete'), [unpriced.t.planUsageUnpricedYetNote(37)]);
    assert.ok(unpriced.t.planUsageUnpricedYetNote(37).includes('37'), lang);
    const unchecked = harness({ lang, detail: planDetail([planFixtures.hidden_unchecked]) });
    assert.deepEqual(cardNote(unchecked, 'usage-incomplete'), [unchecked.t.planUsageIncompleteNote(0, 0)]);
    const absent = harness({ lang, detail: planDetail([planFixtures.hidden_no_local_usage]) });
    assert.deepEqual(cardNote(absent, 'usage-incomplete'), [absent.t.planLocalUsageUnavailableNote]);
    assert.deepEqual(cardNote(harness({ lang, detail: planDetail([planFixtures.shown_standard]) }), 'usage-incomplete'), []);
  }
});

test('requests that belong to no one account are counted beside the amount', () => {
  for (const lang of ['zh', 'en']) {
    const h = harness({ lang, detail: planDetail([planFixtures.shown_unattributed]) });
    assert.deepEqual(cardNote(h, 'unattributed-requests'), [h.t.planUnattributed(287)]);
    assert.deepEqual(cardNote(harness({ lang, detail: planDetail([planFixtures.shown_standard]) }), 'unattributed-requests'), []);
  }
});

test('the estimate is read again by itself only while session logs are being read or priced', () => {
  const h = harness();
  h.load('api/pricingPlanUsage.ts').usePricingPlanCapacity(KEY);
  const { refetchInterval } = h.queries.at(-1);
  const after = (row) => refetchInterval({ state: { status: 'success', data: planDetail([planFixtures.shown_standard, planFixtures[row]]) } });
  assert.equal(after('hidden_reading'), 10000);
  assert.equal(after('hidden_unpriced_yet'), 10000);
  assert.equal(after('hidden_no_local_usage'), false);
  assert.equal(after('shown_standard'), false);
});

const priceDetails = (h) => nodes(nodes(h.render(), (node) => node.type === 'article')[0], (node) => node.type === 'details')[0];
const priceRows = (details) => Object.fromEntries(nodes(details, (node) => node.type === 'li')
  .map((node) => [nodes(node, (child) => child.props.className === 'font-mono')[0].props.children, renderToStaticMarkup(node)]));
// Expected times come from this machine's zone; UTC hosts only exercise the shared path.
const localTime = (iso) => new Date(iso).toLocaleString();
const utcTime = (iso) => new Date(iso).toLocaleString(undefined, { timeZone: 'UTC' });

test('price verification details are absent for older servers and empty signal lists', () => {
  const { price_verification: _absent, ...older } = planFixtures.standard_fresh;
  for (const lang of ['zh', 'en']) {
    for (const item of [older, planFixtures.standard_no_signals]) {
      const h = harness({ lang, detail: planDetail([item]) });
      const html = h.html();
      assert.ok(html.includes('$1,234.56'));
      assert.equal(priceDetails(h), undefined);
      for (const text of [h.t.priceSource, h.t.priceReviewNeeded, h.t.priceVerificationScope]) assert.ok(!html.includes(text));
    }
  }
});

test('fully fresh price verification lists the catalog without asking for a price review', () => {
  for (const lang of ['zh', 'en']) {
    const h = harness({ lang, detail: planDetail([planFixtures.standard_fresh]) });
    const details = priceDetails(h);
    const html = renderToStaticMarkup(details);
    assert.ok(html.includes(h.t.priceSource) && html.includes(h.t.priceVerificationScope));
    assert.ok(html.includes('test-v1'));
    assert.ok(!details.props.open);
    assert.ok(!html.includes(h.t.priceReviewNeeded));
    const rows = priceRows(details);
    assert.deepEqual(Object.keys(rows), ['model-one']);
    assert.ok(rows['model-one'].includes(h.t.priceRecentlyVerified));
    assert.ok(!rows['model-one'].includes('→'));
    for (const text of [h.t.priceStale, h.t.priceUnverified, h.t.priceMissing]) assert.ok(!html.includes(text));
    assert.ok(h.html().includes('$1,234.56'));
  }
});

test('a window priced at two lists names both, how much each priced, and when the later one came into use', () => {
  const catalogs = (h) => nodes(priceDetails(h), (node) => node.props['data-testid'] === 'catalog-used').map(textOf);
  for (const lang of ['zh', 'en']) {
    const h = harness({ lang, detail: planDetail([planFixtures.two_price_lists]) });
    assert.deepEqual(catalogs(h), ['test-v1' + h.t.priceCatalogUse(9, null),
      'test-v2' + h.t.priceCatalogUse(3, localTime('2026-09-14T10:30:00Z'))], lang);
    // One list for everything needs no more than its version.
    assert.deepEqual(catalogs(harness({ lang, detail: planDetail([planFixtures.standard_fresh]) })), ['test-v1'], lang);
  }
  const { price_catalogs: _absent, ...older } = planFixtures.standard_fresh;
  assert.deepEqual(catalogs(harness({ detail: planDetail([older]) })), []);
});

test('stale, unverified, unpriced and missing-price signals each carry their own wording in both languages', () => {
  for (const lang of ['zh', 'en']) {
    const h = harness({ lang, detail: planDetail([planFixtures.standard_review]) });
    const details = priceDetails(h);
    const summary = renderToStaticMarkup(nodes(details, (node) => node.type === 'summary')[0]);
    assert.ok(summary.includes(h.t.priceSource) && summary.includes(h.t.priceReviewNeeded), lang);
    const rows = priceRows(details);
    const verified = (iso) => `${h.t.verifiedAt}: ${localTime(iso)}`;
    const only = (row, expected) => {
      for (const text of [h.t.priceStale, h.t.priceUnverified, h.t.priceMissing, h.t.priceRecentlyVerified]) {
        assert.equal(row.includes(text), expected.includes(text), `${lang}: ${text}`);
      }
    };
    // Stale: canonical mapping shown, verification time in this machine's zone.
    assert.ok(rows['model-alias'].includes('→ model-one'));
    only(rows['model-alias'], [h.t.priceStale]);
    assert.ok(rows['model-alias'].includes(verified('2026-08-01T03:00:00Z')));
    assert.ok(!rows['model-alias'].includes('2026-08-01T03:00:00Z'));
    if (localTime('2026-08-01T03:00:00Z') !== utcTime('2026-08-01T03:00:00Z')) {
      assert.ok(!rows['model-alias'].includes(utcTime('2026-08-01T03:00:00Z')));
    }
    // Unverified: no timestamp to show; a same-name canonical is not repeated.
    only(rows['model-two'], [h.t.priceUnverified]);
    assert.ok(!rows['model-two'].includes(h.t.verifiedAt) && !rows['model-two'].includes('→'));
    // Unpriced: the coverage gap is the only wording, without a canonical model.
    only(rows['model-three'], [h.t.priceMissing]);
    assert.ok(!rows['model-three'].includes(h.t.verifiedAt) && !rows['model-three'].includes('→'));
    // Fresh rates with an unpriced request still report the gap.
    only(rows['model-four'], [h.t.priceMissing, h.t.priceRecentlyVerified]);
    assert.ok(rows['model-four'].includes(verified('2026-09-14T03:00:00Z')));
    // Review signals never touch the amount.
    assert.ok(h.html().includes('$1,234.56'));
    assert.ok(h.html().includes(h.t.planApiEquivalent));
  }
});

test('cycle predictions with incomplete pricing keep the amount beside price verification, without gap labels or tooltips', () => {
  for (const lang of ['zh', 'en']) {
    const h = harness({ lang, detail: planDetail([planFixtures.cycle_incomplete_review]) });
    const article = nodes(h.render(), (node) => node.type === 'article')[0];
    const html = renderToStaticMarkup(article);
    const amount = renderToStaticMarkup(nodes(article, (node) => node.type === 'dd')[0]);
    assert.ok(amount.includes('$82.30') && amount.includes(h.t.planApiEquivalent), lang);
    assert.ok(!amount.includes(h.t.planUnavailable));
    assert.ok(html.includes('25%'));
    assert.ok(html.includes(h.t.priceReviewNeeded) && html.includes(h.t.priceMissing));
    assert.ok(!html.includes('缺失') && !html.includes('沿用'));
    assert.ok(!/\bmissing\b|\bretained\b|\bcarried\b/i.test(html), lang);
    assert.equal(nodes(article, (node) => node.props.role === 'tooltip' || node.props.title).length, 0);
  }
});

test('usage from models without a price is named beside the amount in both languages, never as a silent zero', () => {
  for (const lang of ['zh', 'en']) {
    const h = harness({ lang, detail: planDetail([planFixtures.shown_cycle_unpriced]) });
    const article = nodes(h.render(), (node) => node.type === 'article')[0];
    const notes = nodes(article, (node) => node.props['data-testid'] === 'unpriced-models');
    assert.equal(notes.length, 1, lang);
    const note = renderToStaticMarkup(notes[0]);
    assert.ok(note.includes(h.t.planUnpricedModels(['gpt-9-preview', 'model-next'], 3).replace(/'/g, '&#x27;')), lang);
    assert.ok(note.includes('gpt-9-preview') && note.includes('model-next') && note.includes('3'), lang);
    // The known part still shows as an amount.
    assert.ok(renderToStaticMarkup(article).includes('$2,651.42'), lang);
  }
  for (const changes of [{ unpriced_models: [] }, { unpriced_models: undefined }]) {
    const h = harness({ detail: planDetail([{ ...planFixtures.shown_cycle_unpriced, ...changes }]) });
    const article = nodes(h.render(), (node) => node.type === 'article')[0];
    assert.equal(nodes(article, (node) => node.props['data-testid'] === 'unpriced-models').length, 0);
  }
});

test('the plan page says it covers one limit window and leads to usage by date', () => {
  for (const lang of ['zh', 'en']) {
    const h = harness({ lang, detail: planDetail([planFixtures.shown_standard]) });
    assert.match(h.html(), new RegExp(`${h.t.planWindowOnly} <a href="/usage/overview">[^<]+</a>`));
  }
});

test('the plan page marks estimates as local after importing a computer', () => {
  for (const lang of ['zh', 'en']) {
    const h = harness({ lang, detail: planDetail([planFixtures.shown_standard]), imports: [] });
    assert.ok(!h.html().includes(h.t.planThisComputer));
    h.state.imports = [{
      computer_id: '1'.repeat(64), name: 'Studio workstation', complete: true, requests: 12,
      first_bucket: null, last_bucket: null, exported_at: '2026-12-16T04:00:00Z',
      imported_at: '2026-12-16T04:00:00Z', projects: [],
    }];
    assert.ok(h.html().includes(h.t.planThisComputer));
    assert.ok(h.html().includes('$1,234.56'));
  }
});

test('dollar formatting preserves decimal precision and never rounds a positive sub-cent value to zero', () => {
  for (const [value, expected] of [
    ['999.999', '$1,000.00'], ['1E-7', '&lt; $0.01'], ['9007199254740991.995', '$9,007,199,254,740,992.00'],
  ]) {
    const h = harness({ detail: { account, pricing_plan_estimates: [{
      ...pricingPlanEstimate, estimated_total_usd: value,
    }] } });
    const article = nodes(h.render(), (node) => node.type === 'article')[0];
    assert.ok(renderToStaticMarkup(article).includes(expected));
  }
});

test('main-bucket dollars are never shown for Spark or another account', () => {
  const cycle = { ...pricingPlanEstimate, reason_code: 'pricing_incomplete', estimated_total_usd: '333.00' };
  const unattributed = { status: 'unavailable', reason_code: 'bucket_activity_unattributed', estimated_total_usd: null, delta_usd: null };
  const h = harness({ detail: { account, pricing_plan_estimates: [
    { ...cycle, ...unattributed, limit_id: 'codex_bengalfox', used_percent: 17 },
    { ...cycle, ...unattributed, limit_id: 'codex_bengalfox', window_duration_ms: 18000000, used_percent: 0 },
    { ...cycle, account_key: 'b'.repeat(64) },
  ] } });
  const articles = nodes(h.render(), (node) => node.type === 'article');
  assert.equal(articles.length, 2);
  assert.ok(!h.html().includes('$333.00'));
  assert.ok(renderToStaticMarkup(articles[0]).includes('17%'));
  assert.ok(renderToStaticMarkup(articles[1]).includes('0%'));
});

test('dollar view preserves both Spark windows, unknown names and raw quota keys', () => {
  const spark = { ...pricingPlanEstimate, limit_id: 'codex_bengalfox', status: 'unavailable',
    reason_code: 'bucket_activity_unattributed', estimated_total_usd: null, delta_usd: null,
    delta_used_percent: null, start_snapshot_id: null, interval_start: null, used_percent: 17 };
  const short = { ...spark, window_duration_ms: 18000000, used_percent: 0 };
  const unknown = { ...spark, limit_id: 'constructor' };
  const h = harness({ detail: { account, pricing_plan_estimates: [pricingPlanEstimate, short, spark, unknown] } });
  const articles = nodes(h.render(), (node) => node.type === 'article');
  assert.equal(articles.length, 4);
  assert.equal(articles[0].props['aria-label'], 'Codex ' + h.t.planWeek);
  assert.equal(articles[1].props['aria-label'], 'GPT-5.3-Codex-Spark ' + h.t.planHours(5));
  assert.equal(articles[2].props['aria-label'], 'GPT-5.3-Codex-Spark ' + h.t.planWeek);
  assert.ok(articles[1].key.includes('codex_bengalfox-18000000'));
  assert.notEqual(articles[1].key, articles[2].key);
  assert.ok(renderToStaticMarkup(articles[1]).includes('0%'));
  assert.ok(renderToStaticMarkup(articles[2]).includes('17%'));
  assert.equal(articles[3].props['aria-label'], 'constructor ' + h.t.planWeek);
});

test('dollar query keeps the monitor-refreshed plan cache and renders updated server amounts', async () => {
  const h = harness();
  h.load('api/pricingPlanUsage.ts').usePricingPlanCapacity(KEY);
  const query = h.queries.at(-1);
  assert.deepEqual(query.queryKey, ['account-usage', KEY, 'plan']);
  await query.queryFn();
  assert.equal(h.calls.at(-1).path, '/api/account-usage/' + KEY);
  assert.ok(h.html().includes('$1,234.56'));
  h.state.detail.pricing_plan_estimates = [{ ...pricingPlanEstimate, estimated_total_usd: '9876.54' }];
  assert.ok(h.html().includes('$9,876.54'));
  assert.ok(!h.html().includes('$1,234.56'));
});

test('reset buttons target only their current Codex window and never target Spark', async () => {
  const weekly = currentPricingPlan();
  const short = { ...weekly, window_duration_ms: 18000000 };
  const spark = { ...weekly, limit_id: 'codex_bengalfox' };
  const h = harness({ detail: planDetail([weekly, short, spark]) });
  const articles = nodes(h.render(), (node) => node.type === 'article');
  assert.equal(nodes(articles[0], (node) => node.type === 'button').length, 1);
  assert.equal(nodes(articles[1], (node) => node.type === 'button').length, 1);
  assert.equal(nodes(articles[2], (node) => node.type === 'button').length, 0);
  for (const [index, duration] of [[0, 604800000], [1, 18000000]]) {
    const button = nodes(articles[index], (node) => node.type === 'button')[0];
    assert.equal(button.props.disabled, false);
    assert.equal(button.props.children, h.t.planAnchorReset);
    await confirmReset(h, button);
    assert.deepEqual(h.calls.at(-1), { path: `/api/account-usage/${KEY}/plan-anchor/reset`,
      options: { method: 'POST', body: JSON.stringify({ limit_id: 'codex', window_duration_ms: duration }) } });
  }
  assert.equal(h.calls.length, 2);
  assert.ok(h.calls.every((call) => call.path.endsWith('/plan-anchor/reset')));
  assert.ok(!h.html().includes('dialog'));
});

test('reset hides for invalid, expired and foreign plan windows', () => {
  const now = Date.now();
  const valid = currentPricingPlan();
  for (const changes of [
    { status: 'expired' }, { limit_id: 'codex_bengalfox' }, { source: 'other' },
    { account_key: 'z'.repeat(64) }, { used_percent: null }, { used_percent: -1 },
    { used_percent: 101 }, { used_percent: 1.5 }, { end_snapshot_id: '' },
    { window_duration_ms: 0 }, { window_duration_ms: -1 }, { window_duration_ms: 1.5 },
    { resets_at: 'invalid' }, { observed_at: 'invalid' },
    { resets_at: new Date(now - 60000).toISOString() },
    { observed_at: new Date(now + 60000).toISOString() },
    { observed_at: new Date(Date.parse(valid.resets_at) - valid.window_duration_ms - 1).toISOString() },
  ]) {
    const h = harness({ detail: planDetail([{ ...valid, ...changes }]) });
    assert.equal(nodes(h.render(), (node) => node.type === 'article')
      .flatMap((article) => nodes(article, (node) => node.type === 'button')).length, 0, JSON.stringify(changes));
    assert.equal(h.calls.length, 0);
  }
});

test('reset permits valid collecting and incomplete windows without requiring an existing amount', () => {
  for (const changes of [
    { status: 'collecting', estimated_total_usd: null, used_percent: 0 },
    { status: 'unavailable', reason_code: 'pricing_incomplete', estimated_total_usd: null },
    { status: 'unavailable', reason_code: 'pricing_unavailable', estimated_total_usd: null },
  ]) {
    const h = harness({ detail: planDetail([currentPricingPlan(changes)]) });
    const article = nodes(h.render(), (node) => node.type === 'article')[0];
    const button = nodes(article, (node) => node.type === 'button')[0];
    assert.equal(button.props.disabled, false);
  }
});

test('resetting the calculation start asks first: what is lost and how far, focus on cancel, and cancel writes nothing', async () => {
  const h = harness({ detail: planDetail([currentPricingPlan()]) });
  const article = nodes(h.render(), (node) => node.type === 'article')[0];
  const window = article.props['aria-label'];
  await nodes(article, (node) => node.type === 'button')[0].props.onClick();
  const dialog = nodes(h.render(), (node) => node.props?.role === 'dialog')[0];
  const text = textOf(dialog);
  for (const shown of [h.t.planAnchorResetConfirm, h.t.planAnchorResetLoses]) assert.ok(text.includes(shown), shown);
  assert.ok(text.includes(window), 'the scope names this account\'s limit and window');
  const cancel = nodes(dialog, (node) => node.type === 'button' && node.props.variant === 'outline')[0];
  const focus = nodes(dialog, (node) => node.props?.['data-initial-focus'])[0];
  assert.ok(focus && focus.props.ref && focus.props.ref === cancel.props.ref, 'the focus starts on cancel');
  await cancel.props.onClick();
  assert.equal(nodes(h.render(), (node) => node.props?.role === 'dialog').length, 0);
  assert.equal(h.calls.length, 0);
  // Asked again and confirmed: one write, and the page says it is done.
  await confirmReset(h, nodes(nodes(h.render(), (node) => node.type === 'article')[0], (node) => node.type === 'button')[0]);
  assert.equal(h.calls.length, 1);
  assert.equal(nodes(h.render(), (node) => node.props?.role === 'dialog').length, 0);
  assert.match(h.html(), new RegExp(`role="status"[^>]*>${h.t.planAnchorResetDone}<`));
});

test('reset prevents duplicate clicks and stays pending through successful plan refresh', async () => {
  let finishReset;
  let finishInvalidation;
  const original = currentPricingPlan();
  const afterReset = { ...original, status: 'collecting', estimated_total_usd: null, delta_usd: null,
    delta_used_percent: null, start_snapshot_id: null, interval_start: null,
    last_estimated_total_usd: null, last_estimate_observed_at: null };
  const h = harness({ detail: planDetail([original]), resetDetail: planDetail([afterReset]),
    resetWait: new Promise((resolve) => { finishReset = resolve; }),
    invalidationWait: new Promise((resolve) => { finishInvalidation = resolve; }) });
  const article = nodes(h.render(), (node) => node.type === 'article')[0];
  const button = nodes(article, (node) => node.type === 'button')[0];
  await button.props.onClick();
  const confirm = confirmButton(h);
  const first = confirm.props.onClick();
  await confirm.props.onClick();
  assert.equal(h.calls.length, 1);
  let pending = nodes(h.render(), (node) => node.type === 'button' && node.props.children === h.t.planAnchorResetting)[0];
  assert.equal(pending.props.disabled, true);
  assert.equal(pending.props['aria-busy'], true);
  assert.ok(h.html().includes('$1,234.56'));
  finishReset();
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(h.invalidations, [{ queryKey: ['account-usage', KEY, 'plan'], exact: true }]);
  pending = nodes(h.render(), (node) => node.type === 'button' && node.props.children === h.t.planAnchorResetting)[0];
  assert.equal(pending.props.disabled, true);
  await pending.props.onClick();
  assert.equal(h.calls.length, 1);
  finishInvalidation();
  await first;
  assert.ok(!h.html().includes('$1,234.56'));
  assert.ok(h.html().includes(h.t.planCollecting));
  assert.equal(nodes(h.render(), (node) => node.type === 'button' && node.props.children === h.t.planAnchorReset)[0].props.disabled, false);
  h.state.detail = planDetail([{ ...original, estimated_total_usd: '50.00' }]);
  assert.ok(h.html().includes('$50.00'));
  assert.equal(h.calls.length, 1);
});

test('failed reset preserves the old amount, shows the error and allows retry', async () => {
  const h = harness({ detail: planDetail([currentPricingPlan()]), resetError: 'No current saved window' });
  const article = nodes(h.render(), (node) => node.type === 'article')[0];
  await confirmReset(h, nodes(article, (node) => node.type === 'button')[0]);
  assert.ok(h.html().includes('$1,234.56'));
  assert.ok(nodes(h.render(), (node) => node.props?.role === 'alert')
    .some((node) => node.props.children === 'No current saved window'));
  assert.equal(h.invalidations.length, 0);
  const button = nodes(h.render(), (node) => node.type === 'button' && node.props.children === h.t.planAnchorReset)[0];
  assert.equal(button.props.disabled, false);
  delete h.state.resetError;
  await confirmButton(h).props.onClick();
  assert.ok(!h.html().includes('No current saved window'));
  assert.deepEqual(h.invalidations, [{ queryKey: ['account-usage', KEY, 'plan'], exact: true }]);
  assert.equal(h.calls.length, 2);
  assert.ok(h.calls.every((call) => call.path.endsWith('/plan-anchor/reset')));
});

test('reset mutation encodes account paths, strips unsupported request fields and does not retry writes', async () => {
  const anchor = { account_key: KEY, limit_id: 'codex', window_duration_ms: 18000000,
    snapshot_id: 'latest-server-selected', observed_at: end.observed_at, used_percent: 12,
    resets_at: start.resets_at, reset_at: end.observed_at, revision: 1 };
  const h = harness({ resetResult: anchor });
  h.load('api/pricingPlanUsage.ts').useResetPricingPlanAnchor('account/one');
  const mutation = h.mutations.at(-1);
  const result = await mutation.mutationFn({ limit_id: 'codex', window_duration_ms: 18000000,
    snapshot_id: 'client-cannot-select', resets_at: 'client-cannot-select' });
  assert.deepEqual(result, anchor);
  assert.equal(mutation.retry, false);
  assert.deepEqual(h.calls, [{ path: '/api/account-usage/account%2Fone/plan-anchor/reset',
    options: { method: 'POST', body: '{"limit_id":"codex","window_duration_ms":18000000}' } }]);
  await mutation.onSuccess(result);
  assert.deepEqual(h.invalidations, [{ queryKey: ['account-usage', 'account/one', 'plan'], exact: true }]);
});

test('every part of the page reads the one account detail', async () => {
  const h = harness();
  h.render();
  assert.deepEqual([...new Set(h.detailReads)], [KEY]);
  h.load('api/pricingPlanUsage.ts').usePricingPlanCapacity(KEY);
  const query = h.queries.at(-1);
  assert.deepEqual(query.queryKey, ['account-usage', KEY, 'plan']);
  assert.equal(query.refetchInterval({ state: { status: 'success' } }), false);
  assert.equal(query.refetchInterval({ state: { status: 'error' } }), 10000);
  await query.queryFn();
  assert.equal(h.calls.at(-1).path, '/api/account-usage/' + KEY);
});

test('account alias editing remains available and failure preserves the draft', async () => {
  const h = harness({ labelError: '保存失败，请重试' });
  const field = () => nodes(h.render(), (node) => node.type === 'input' && !node.props.type)[0];
  field().props.onChange({ target: { value: 'Personal Codex' } });
  const save = () => nodes(h.render(), (node) => node.type === 'form' && node.props['aria-label'] === h.t.label)[0].props.onSubmit({ preventDefault() {} });
  await save();
  assert.equal(field().props.value, 'Personal Codex');
  assert.ok(h.html().includes('保存失败，请重试'));
  h.state.labelError = null;
  await save();
  assert.equal(h.calls.at(-1).label, 'Personal Codex');
  assert.ok(h.html().includes(h.t.labelSaved));
});

test('read hooks recover connections without replaying capture mutations', async () => {
  const h = harness();
  const api = h.load('api/accountUsage.ts');
  api.usePricingAccounts();
  h.load('api/pricingPlanUsage.ts').usePricingPlanCapacity(KEY);
  assert.equal(h.calls.length, 0);
  for (const query of h.queries) {
    assert.equal(query.refetchOnWindowFocus, true);
    assert.equal(query.refetchOnReconnect, true);
    assert.equal(query.retry, false);
    // The account list only changes on capture (which invalidates it) or a login switch.
    if (query.queryKey.length === 1) assert.equal(query.refetchInterval, 60000);
    else assert.equal(query.refetchInterval({ state: { status: 'error' } }), 10000);
    await query.queryFn();
  }
  api.useCapturePricingAccount();
  await h.mutations.at(-1).mutationFn();
  assert.deepEqual(h.calls.at(-1), { path: '/api/account-usage/capture', options: { method: 'POST', body: '{}' } });
});

test('monitor intervals only accept whole seconds from 30 through 1800', () => {
  const { monitorIntervalMilliseconds } = harness().load('lib/account-usage.ts');
  assert.equal(monitorIntervalMilliseconds('30'), 30000);
  assert.equal(monitorIntervalMilliseconds('300'), 300000);
  assert.equal(monitorIntervalMilliseconds('1800'), 1800000);
  for (const value of ['', '29', '1801', '30.5', 'NaN', '-30', '1e3']) {
    assert.equal(monitorIntervalMilliseconds(value), null);
  }
});

test('epoch millisecond conversion preserves UTC and rejects invalid or nonnumeric input', () => {
  const { epochMsToIso } = harness().load('lib/datetime.ts');
  assert.equal(epochMsToIso(0), '1970-01-01T00:00:00.000Z');
  assert.equal(epochMsToIso(-1), '1969-12-31T23:59:59.999Z');
  assert.equal(epochMsToIso(Date.UTC(2026, 8, 14, 10, 5)), '2026-09-14T10:05:00.000Z');
  for (const value of [NaN, Infinity, -Infinity, 8.64e15 + 1, -8.64e15 - 1, null, undefined, '0']) {
    assert.equal(epochMsToIso(value), null);
  }
});

test('an unconfigured monitor stays disabled until a verified capture or explicit enable', async () => {
  const h = harness();
  const initial = h.html();
  assert.ok(initial.includes(h.t.monitorDisabled));
  assert.ok(initial.includes(h.t.monitorRuntimeStopped));
  assert.ok(initial.includes(h.t.monitorSingleSource));
  assert.equal(h.calls.length, 0);
  const field = nodes(h.render(), (node) => node.type === 'input' && node.props.type === 'number')[0];
  field.props.onChange({ target: { value: '900' } });
  const form = nodes(h.render(), (node) => node.type === 'form' && node.props['aria-label'] === h.t.monitorTitle)[0];
  form.props.onSubmit({ preventDefault() {} });
  await new Promise(setImmediate);
  assert.deepEqual(h.calls.at(-1), { monitor: { key: KEY, settings: { enabled: true, interval_ms: 900000 } } });
  assert.ok(h.html().includes(h.t.monitorSaved));
  assert.ok(h.html().includes(h.t.monitorWaiting));
  assert.ok(h.html().includes(h.t.monitorRuntimeStopped));
  assert.ok(!h.html().includes(h.t.captured));
  assert.equal(h.state.monitor.last_finished_at, null);
});

test('a server-enabled verified account is displayed without a redundant settings write', () => {
  const h = harness({ monitor: { ...monitorState, status: 'waiting', runtime_running: true,
    settings: { enabled: true, interval_ms: 1800000 }, revision: 1 } });
  assert.ok(h.html().includes(h.t.monitorEnabled));
  assert.ok(h.html().includes(h.t.monitorWaiting));
  assert.ok(!h.html().includes(h.t.monitorRuntimeStopped));
  assert.equal(h.calls.length, 0);
});

test('monitor conflicts preserve the interval and paused-account state is explicit', async () => {
  const h = harness({ monitorError: '请先暂停已有账号监控', monitor: { ...monitorState,
    status: 'paused_account_changed', last_error: '本机账号已切换' } });
  assert.ok(h.html().includes(h.t.monitorAccountChanged));
  const field = () => nodes(h.render(), (node) => node.type === 'input' && node.props.type === 'number')[0];
  field().props.onChange({ target: { value: '30' } });
  nodes(h.render(), (node) => node.type === 'form' && node.props['aria-label'] === h.t.monitorTitle)[0].props.onSubmit({ preventDefault() {} });
  await new Promise(setImmediate);
  assert.equal(field().props.value, '30');
  assert.equal(h.state.monitor.settings.enabled, false);
  assert.ok(h.html().includes('请先暂停已有账号监控'));
});

test('monitor displays persisted intervals in seconds without changing five-minute settings or defaults', () => {
  for (const [enabled, interval, displayed] of [[true, 300000, '300'], [false, 1800000, '1800']]) {
    const h = harness({ monitor: { ...monitorState, settings: { enabled, interval_ms: interval }, runtime_running: true } });
    const field = nodes(h.render(), (node) => node.type === 'input' && node.props.type === 'number')[0];
    assert.equal(field.props.value, displayed);
    assert.equal(field.props.min, 30);
    assert.equal(field.props.max, 1800);
    assert.equal(field.props.step, 1);
    assert.equal(h.calls.length, 0);
    assert.deepEqual(h.state.monitor.settings, { enabled, interval_ms: interval });
  }
});

test('monitor submits the thirty-second and thirty-minute boundaries as exact milliseconds', async () => {
  for (const [seconds, interval] of [['30', 30000], ['1800', 1800000]]) {
    const h = harness({ monitor: { ...monitorState, runtime_running: true } });
    const field = nodes(h.render(), (node) => node.type === 'input' && node.props.type === 'number')[0];
    field.props.onChange({ target: { value: seconds } });
    const form = nodes(h.render(), (node) => node.type === 'form' && node.props['aria-label'] === h.t.monitorTitle)[0];
    form.props.onSubmit({ preventDefault() {} });
    await new Promise(setImmediate);
    assert.deepEqual(h.calls, [{ monitor: { key: KEY, settings: { enabled: true, interval_ms: interval } } }]);
    assert.equal(nodes(h.render(), (node) => node.type === 'input' && node.props.type === 'number')[0].props.value, seconds);
  }
});

test('invalid monitor seconds never issue a settings write or alter the stored interval', async () => {
  for (const value of ['29', '1801', '30.5', '']) {
    const h = harness({ monitor: { ...monitorState, runtime_running: true } });
    nodes(h.render(), (node) => node.type === 'input' && node.props.type === 'number')[0].props.onChange({ target: { value } });
    const form = nodes(h.render(), (node) => node.type === 'form' && node.props['aria-label'] === h.t.monitorTitle)[0];
    form.props.onSubmit({ preventDefault() {} });
    await new Promise(setImmediate);
    assert.equal(h.calls.length, 0);
    assert.equal(h.state.monitor.settings.interval_ms, 300000);
    assert.ok(h.html().includes(h.t.monitorIntervalError));
  }
});

test('pause submits only disabled settings and preserves the saved interval', async () => {
  const h = harness({ monitor: { ...monitorState, settings: { enabled: true, interval_ms: 600000 },
    status: 'waiting', runtime_running: true } });
  nodes(h.render(), (node) => node.type === 'input' && node.props.type === 'number')[0].props.onChange({ target: { value: '' } });
  const pause = nodes(h.render(), (node) => node.type === 'button' && node.props.children === h.t.monitorPause)[0];
  pause.props.onClick(); await new Promise(setImmediate);
  assert.deepEqual(h.calls.at(-1), { monitor: { key: KEY, settings: { enabled: false } } });
  assert.equal(h.state.monitor.settings.interval_ms, 600000);
  assert.ok(h.html().includes(h.t.monitorPaused));
  assert.equal(h.calls.some((call) => call.capture), false);
});

test('monitor polling is a lightweight GET and refreshes detail only after a new completion', async () => {
  const h = harness();
  const api = h.load('api/accountUsage.ts');
  api.usePricingMonitor(KEY);
  const query = h.queries.at(-1);
  assert.equal(query.refetchInterval, 10000);
  await query.queryFn();
  assert.equal(h.invalidations.length, 0);
  h.state.cachedMonitor = structuredClone(h.state.monitor);
  h.state.monitor.last_finished_at = '2026-09-14T11:05:00Z';
  await query.queryFn();
  assert.deepEqual(h.invalidations, [
    { queryKey: ['account-usage', KEY, 'plan'], exact: true },
  ]);
  h.state.cachedMonitor = structuredClone(h.state.monitor);
  await query.queryFn();
  assert.equal(h.invalidations.length, 1);
  // An idle round is skipped without finishing a sample: nothing new to load.
  h.state.cachedMonitor = structuredClone(h.state.monitor);
  h.state.monitor.last_skipped_at = '2026-09-14T11:05:30Z';
  await query.queryFn();
  assert.equal(h.invalidations.length, 1);
  // A failed round finishes but saves nothing.
  h.state.cachedMonitor = structuredClone(h.state.monitor);
  h.state.monitor = { ...h.state.monitor, status: 'error', last_error: 'x', last_finished_at: '2026-09-14T11:06:00Z' };
  await query.queryFn();
  assert.equal(h.invalidations.length, 1);
  assert.ok(h.calls.every((call) => call.path === `/api/account-usage/${KEY}/monitor` && !call.options));
  api.useUpdatePricingMonitor();
  const mutation = h.mutations.at(-1);
  const input = { key: KEY, settings: { enabled: true, interval_ms: 300000 } };
  await mutation.mutationFn(input);
  assert.equal(h.calls.at(-1).options.method, 'PUT');
  assert.deepEqual(JSON.parse(h.calls.at(-1).options.body), input.settings);
  await mutation.mutationFn({ key: KEY, settings: { enabled: false } });
  assert.deepEqual(JSON.parse(h.calls.at(-1).options.body), { enabled: false });
});

test('legacy twenty-four-hour monitoring can pause without resubmitting or shortening its interval', async () => {
  const h = harness({ monitor: { ...monitorState, settings: { enabled: true, interval_ms: 86400000 },
    status: 'waiting', runtime_running: true } });
  const field = () => nodes(h.render(), (node) => node.type === 'input' && node.props.type === 'number')[0];
  assert.equal(field().props.value, '86400');
  assert.equal(field().props.max, 1800);
  assert.equal(h.calls.length, 0);
  const form = nodes(h.render(), (node) => node.type === 'form' && node.props['aria-label'] === h.t.monitorTitle)[0];
  const save = nodes(form, (node) => node.type === 'button' && node.props.type === 'submit')[0];
  assert.equal(save.props.disabled, true);
  const pause = nodes(form, (node) => node.type === 'button' && node.props.children === h.t.monitorPause)[0];
  assert.equal(pause.props.disabled, false);
  pause.props.onClick(); await new Promise(setImmediate);
  assert.deepEqual(h.calls, [{ monitor: { key: KEY, settings: { enabled: false } } }]);
  assert.deepEqual(h.state.monitor.settings, { enabled: false, interval_ms: 86400000 });
  assert.equal(field().props.value, '86400');
  assert.ok(h.html().includes(h.t.monitorPaused));
  field().props.onChange({ target: { value: '30' } });
  nodes(h.render(), (node) => node.type === 'form' && node.props['aria-label'] === h.t.monitorTitle)[0].props.onSubmit({ preventDefault() {} });
  await new Promise(setImmediate);
  assert.deepEqual(h.calls.at(-1), { monitor: { key: KEY, settings: { enabled: true, interval_ms: 30000 } } });
});

test('a monitor completion arriving with a settings response also refreshes its account detail', () => {
  const h = harness({ cachedMonitor: structuredClone(monitorState) });
  h.load('api/accountUsage.ts').useUpdatePricingMonitor();
  const result = { ...monitorState, last_finished_at: '2026-09-14T11:05:00Z' };
  h.mutations.at(-1).onSuccess(result, { key: KEY });
  assert.deepEqual(h.invalidations, [
    { queryKey: ['account-usage', KEY, 'plan'], exact: true },
    { queryKey: ['account-usage', KEY, 'monitor'], exact: true },
  ]);
  assert.equal(h.state.cachedMonitor, result);
});

test('confirmed login changes select existing accounts until the user chooses history', () => {
  const other = { ...account, account_key: 'b'.repeat(64), label: 'Other' };
  const h = harness({ accounts: [account, other], currentAccountKey: other.account_key });
  const select = () => nodes(h.render(), (node) => node.type === 'select')[0];
  assert.equal(select().props.value, other.account_key);
  h.state.currentAccountKey = KEY;
  assert.equal(select().props.value, KEY);
  select().props.onChange({ target: { value: other.account_key } });
  assert.equal(select().props.value, other.account_key);
  assert.equal(h.calls.length, 0);
});

test('capturing the current account continues following later confirmed logins', () => {
  const other = { ...account, account_key: 'b'.repeat(64), label: 'Other' };
  const h = harness({ accounts: [account, other], currentAccountKey: KEY });
  const select = () => nodes(h.render(), (node) => node.type === 'select')[0];
  nodes(h.render(), (node) => node.type === 'button'
    && node.props.children?.includes?.(h.t.capture))[0].props.onClick();
  assert.equal(select().props.value, KEY);
  h.state.currentAccountKey = other.account_key;
  assert.equal(select().props.value, other.account_key);
  assert.deepEqual(h.calls, [{ capture: true }]);
});

test('capture publishes its verified account before a list refresh and retains existing history', () => {
  const other = { ...account, account_key: 'b'.repeat(64), label: 'Other' };
  for (const cachedAccounts of [undefined, { accounts: [other], current_account_key: other.account_key },
    { accounts: [other, { ...account, label: 'Old label' }], current_account_key: other.account_key }]) {
    const h = harness({ cachedAccounts });
    h.load('api/accountUsage.ts').useCapturePricingAccount();
    h.mutations.at(-1).onSuccess({ account });
    assert.equal(h.state.cachedAccounts.current_account_key, KEY);
    assert.deepEqual(h.state.cachedAccounts.accounts, cachedAccounts ? [other, account] : [account]);
    assert.deepEqual(h.invalidations, [{ queryKey: ['account-usage'] }]);
    assert.equal(h.state.cachedMonitor, undefined);
  }
});

test('choosing history after a capture preserves the explicit choice across login changes', () => {
  const other = { ...account, account_key: 'b'.repeat(64), label: 'Other' };
  const h = harness({ accounts: [account, other], currentAccountKey: KEY });
  const select = () => nodes(h.render(), (node) => node.type === 'select')[0];
  nodes(h.render(), (node) => node.type === 'button'
    && node.props.children?.includes?.(h.t.capture))[0].props.onClick();
  select().props.onChange({ target: { value: other.account_key } });
  h.state.currentAccountKey = other.account_key;
  assert.equal(select().props.value, other.account_key);
  h.state.currentAccountKey = KEY;
  assert.equal(select().props.value, other.account_key);
  assert.deepEqual(h.calls, [{ capture: true }]);
});

test('connection errors keep the last amount and explain automatic read recovery', () => {
  const error = new Error('Failed to fetch');
  error.name = 'ApiConnectionError';
  for (const lang of ['zh', 'en']) {
    const h = harness({ connectionError: error, lang });
    assert.ok(h.html().includes(h.t.connectionUnavailable));
    assert.ok(h.html().includes('$1,234.56'));
    assert.ok(!h.html().includes('Failed to fetch'));
    h.state.connectionError = null;
    assert.ok(!h.html().includes(h.t.connectionUnavailable));
    assert.ok(h.html().includes('$1,234.56'));
  }
});

test('query failure retains cached plan results and a later read restores the query', async () => {
  const { QueryClient } = require('@tanstack/react-query');
  const h = harness();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  h.load('api/pricingPlanUsage.ts').usePricingPlanCapacity(KEY);
  const options = h.queries.at(-1);
  const data = planDetail([pricingPlanEstimate]);
  try {
    await client.fetchQuery({ ...options, queryFn: async () => data });
    await assert.rejects(client.fetchQuery({ ...options, queryFn: async () => { throw new Error('offline'); } }));
    assert.deepEqual(client.getQueryData(options.queryKey), data);
    assert.equal(options.refetchInterval({ state: client.getQueryState(options.queryKey) }), 10000);
    const recovered = { ...data, snapshot_count: 2 };
    await client.fetchQuery({ ...options, queryFn: async () => recovered });
    assert.deepEqual(client.getQueryData(options.queryKey), recovered);
    assert.equal(options.refetchInterval({ state: client.getQueryState(options.queryKey) }), false);
  } finally { client.clear(); }
});

test('monitor panel explains the idle gate and shows the last skipped round', () => {
  const skipped = '2026-09-29T12:00:30Z';
  for (const lang of ['zh', 'en']) {
    const h = harness({ lang, monitor: { ...monitorState, settings: { enabled: true, interval_ms: 30000 },
      status: 'waiting', runtime_running: true, last_skipped_at: skipped } });
    const html = h.html();
    assert.ok(html.includes(h.t.monitorIdleGate), lang);
    assert.ok(html.includes(h.t.monitorLastSkipped), lang);
    // The 2-hour idle fallback (founder ruling 2026-09-29) is stated to the user.
    assert.ok(h.t.monitorIdleGate.includes(lang === 'zh' ? '2 小时' : '2 hours'), lang);
    assert.ok(!h.t.monitorIdleGate.includes('30'), lang);
  }
  const never = harness({ monitor: { ...monitorState, last_skipped_at: null } });
  const cells = nodes(never.render(), (node) => node.type === 'dt' && node.props.children === never.t.monitorLastSkipped);
  assert.equal(cells.length, 1);
});

test('only a finished, successful round refreshes the estimates', () => {
  const { monitorSavedNewData } = harness().load('lib/account-usage.ts');
  const before = { last_finished_at: '2026-09-29T12:00:00Z', status: 'waiting' };
  assert.equal(monitorSavedNewData(undefined, { ...before }), false);
  assert.equal(monitorSavedNewData(before, { ...before }), false);
  assert.equal(monitorSavedNewData(before, { last_finished_at: '2026-09-29T12:00:31Z', status: 'waiting' }), true);
  assert.equal(monitorSavedNewData(before, { last_finished_at: '2026-09-29T12:00:31Z', status: 'error' }), false);
  assert.equal(monitorSavedNewData(before, { last_finished_at: '2026-09-29T12:00:31Z',
    status: 'paused_account_changed' }), false);
  assert.equal(monitorSavedNewData(before, { last_finished_at: null, status: 'waiting' }), false);
});

const bundledCatalog = { version: 'openai-2026-12-09.2', catalog_sha256: 'd'.repeat(64),
  verified_at: '2026-12-09T11:48:06Z', origin: 'bundled', verification: 'manual', local_problem: null };
const fetchedCatalog = { ...bundledCatalog, version: 'litellm-2026-12-10-5a4edff9', catalog_sha256: 'c'.repeat(64),
  verified_at: '2026-12-10T02:00:00Z', origin: 'local', verification: 'fetched' };
const autoUpdate = { last_attempt: null, last_success_at: null };
const withCatalog = (catalog, rows = [planFixtures.shown_standard]) => ({ ...planDetail(rows), price_catalog: catalog });
const statusLine = (h) => nodes(h.render(), (node) => node.props['data-testid'] === 'catalog-status');
const at = (value) => harness().load('lib/datetime.ts').formatDateTimeSystemLocale(value);
const unescape = (text) => text.replace(/&#x27;/g, "'").replace(/&gt;/g, '>').replace(/&amp;/g, '&');
const textOf = (node) => unescape(renderToStaticMarkup(node).replace(/<[^>]+>/g, ''));
function catalogRow(h, name) {
  const [row] = nodes(statusLine(h), (node) => node.type === 'div'
    && React.Children.toArray(node.props.children).some((child) => child.type === 'dt' && textOf(child) === name));
  return row ? textOf(nodes(row, (node) => node.type === 'dd')[0]) : '';
}
function expectedCatalogText(lang, catalog) {
  const time = at(catalog.verified_at);
  return lang === 'zh' ? `版本 ${catalog.version}，更新于 ${time}` : `Version ${catalog.version} (updated ${time})`;
}

const refreshAttempt = (started_at, outcome, details = {}) => ({
  started_at, outcome, error: null, error_model: null, error_status: null, skipped: {}, ...details,
});

test('the account price status is read-only even with an older server response', async () => {
  for (const enabled of [true, false]) {
    const legacy = { enabled, last_attempt: refreshAttempt('2026-12-10T03:00:00Z', 'unchanged'),
      last_success_at: '2026-12-10T03:00:14Z' };
    const h = harness({ detail: withCatalog(fetchedCatalog), autoUpdate: legacy });
    assert.equal(nodes(h.render(), (node) => node.props.role === 'switch').length, 0);
    assert.equal(catalogRow(h, 'Codex'), expectedCatalogText('zh', fetchedCatalog));
    assert.equal(catalogRow(h, 'Claude'), '');
    const query = h.queries.find((options) => options.queryKey[1] === 'pricing-auto-update');
    assert.deepEqual(await query.queryFn(), legacy);
    assert.deepEqual(h.calls, [{ path: '/api/pricing/auto-update', options: undefined }]);
  }
});

test('catalog metadata stays visible without exposing the refresh outcome', () => {
  const startedAt = '2026-12-10T03:00:00Z';
  const claudeCatalog = { ...fetchedCatalog, version: 'claude-local-v1', verified_at: '2026-12-10T03:00:14Z' };
  const attempts = [
    refreshAttempt(startedAt, 'failed', { error: 'rate_jump', error_model: 'model-one' }),
    refreshAttempt(startedAt, 'updated'),
    refreshAttempt(startedAt, 'unchanged'),
  ];
  for (const lang of ['zh', 'en']) {
    for (const attempt of attempts) {
      const state = { ...autoUpdate, configured: false, codex_catalog: bundledCatalog, claude_catalog: claudeCatalog,
        last_attempt: attempt, claude_last_attempt: attempt };
      const h = harness({ lang, detail: withCatalog({ ...bundledCatalog, local_problem: 'invalid' }), autoUpdate: state });
      assert.doesNotMatch(h.html(),
        /model-one|更新失败|Update failed|价格表已更新|Price list updated|价格表无变化|Price list unchanged/, lang);
      assert.ok(!h.html().includes(at(startedAt)), lang);
      assert.equal(catalogRow(h, 'Codex'), expectedCatalogText(lang, bundledCatalog), lang);
      assert.equal(catalogRow(h, 'Claude'), expectedCatalogText(lang, claudeCatalog), lang);
      assert.equal(nodes(h.render(), (node) => node.props.role === 'switch').length, 0, lang);
    }
  }
});

test('existing price list origins share the same version and update time format', () => {
  const configuredCatalog = { ...bundledCatalog, origin: 'env', version: 'configured-v1' };
  for (const lang of ['zh', 'en']) {
    for (const catalog of [bundledCatalog, fetchedCatalog, configuredCatalog]) {
      const h = harness({ lang, detail: withCatalog(catalog),
        autoUpdate: { ...autoUpdate, configured: catalog.origin === 'env' } });
      assert.equal(catalogRow(h, 'Codex'), expectedCatalogText(lang, catalog), lang);
      assert.doesNotMatch(h.html(), /不自动拉取更新|suspends automatic downloads/, lang);
    }
  }
});

test('catalog reads may fail or omit either catalog without displaying a notice', () => {
  const autoUpdateError = new Error('fixture pricing status read failure');
  const cases = [
    { accountCatalog: bundledCatalog, autoUpdateError, visible: ['Codex'] },
    { accountCatalog: null, autoUpdate: { ...autoUpdate, claude_catalog: fetchedCatalog }, visible: ['Claude'] },
    { accountCatalog: undefined, autoUpdate: { ...autoUpdate, claude_catalog: null }, visible: [] },
    { accountCatalog: null, autoUpdateError, visible: [] },
  ];
  for (const { accountCatalog, visible, ...status } of cases) {
    const h = harness({ detail: withCatalog(accountCatalog), ...status });
    const lines = statusLine(h);
    assert.equal(lines.length, visible.length > 0 ? 1 : 0);
    assert.deepEqual(nodes(lines, (node) => node.type === 'dt').map(textOf), visible);
    assert.equal(nodes(h.render(), (node) => node.props.role === 'alert').length, 0);
    assert.ok(!h.html().includes(autoUpdateError.message));
  }
});

test('the Codex version comes with the estimates even if the refresh status reports a different catalog', () => {
  const state = { ...autoUpdate, codex_catalog: bundledCatalog, claude_catalog: null };
  const h = harness({ detail: withCatalog(fetchedCatalog, [planFixtures.fetched_rates]), autoUpdate: state });
  assert.equal(catalogRow(h, 'Codex'), expectedCatalogText('zh', fetchedCatalog));
});

test('fetched rates read as fetched at a time, never as verified within 30 days', () => {
  for (const lang of ['zh', 'en']) {
    const h = harness({ lang, detail: planDetail([planFixtures.fetched_rates]) });
    const rows = priceRows(priceDetails(h));
    const fetchedAt = planFixtures.fetched_rates.price_verification[0].verified_at;
    assert.ok(unescape(rows['gpt-6-luna']).includes(h.t.priceFetchedAt(localTime(fetchedAt))), lang);
    assert.ok(!rows['gpt-6-luna'].includes(h.t.priceRecentlyVerified), lang);
    assert.ok(!rows['gpt-6-luna'].includes(h.t.verifiedAt), lang);
    // A person's verification keeps its wording.
    const manual = priceRows(priceDetails(harness({ lang, detail: planDetail([planFixtures.standard_fresh]) })));
    assert.ok(manual['model-one'].includes(h.t.priceRecentlyVerified), lang);
  }
});
