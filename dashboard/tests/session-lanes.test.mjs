// Execution lanes: geometry (buckets and instants to percent), tree order, state
// labels, and the timeline as rendered, in both languages. Fixtures follow
// aiteam.types.ExecutionLanes; tests/unit/api/test_execution_lanes_e2e.py checks the
// same fields against the real API.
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

function loader(mocks) {
  const cache = new Map();
  const ui = new Proxy({}, { get: (_, name) => ({ children, className, title }) =>
    React.createElement(name === 'TableRow' ? 'tr' : 'span', { className, title, 'data-ui': name }, children) });
  const icons = new Proxy({}, { get: (_, name) => (props) =>
    React.createElement('i', { 'data-icon': name, 'aria-label': props['aria-label'], style: props.style }) });
  function load(path) {
    let absolute = path.startsWith('@/') ? resolve(SRC, path.slice(2)) : resolve(SRC, path);
    absolute = ['', '.ts', '.tsx', '/index.ts'].map((suffix) => absolute + suffix).find(existsSync);
    assert.ok(absolute, `Missing source: ${path}`);
    if (cache.has(absolute)) return cache.get(absolute).exports;
    const output = ts.transpileModule(readFileSync(absolute, 'utf8'), { compilerOptions: {
      module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX,
    } }).outputText;
    const module = { exports: {} };
    cache.set(absolute, module);
    new Function('require', 'module', 'exports', output)((name) => {
      if (name in mocks) return mocks[name];
      if (name === 'lucide-react') return icons;
      if (name.startsWith('@/components/ui/')) return ui;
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
  return load;
}

const languages = {};
{
  const load = loader({ './zh': {} });
  languages.zh = load('i18n/zh.ts').zh;
  languages.en = load('i18n/en.ts').en;
}

function world(lang, mocks = {}) {
  const t = languages[lang];
  const load = loader({
    '@/i18n': { useT: () => t },
    'react-router-dom': { Link: ({ children, to, className }) => React.createElement('a', { href: to, className }, children) },
    '@/components/workflows/RunStatus': { RunStatusBadge: ({ status }) => React.createElement('span', null, status) },
    ...mocks,
  });
  return { t, load };
}

const geometry = world('zh').load('lib/laneGeometry.ts');
const H = 3600 * 1000;
const T0 = Date.UTC(2026, 10, 20, 12, 0, 0);
const iso = (offsetMs) => new Date(T0 + offsetMs).toISOString();
const WINDOW = { start: iso(0), end: iso(6 * H), bucket_seconds: 300, bucket_count: 72, span_all: false };

test('buckets and instants map to percent of the window', () => {
  assert.deepEqual(geometry.bucketBox(36, 72), { left: 50, width: 100 / 72 });
  assert.equal(geometry.timePercent(iso(3 * H), WINDOW), 50);
  assert.equal(geometry.timePercent(iso(-1), WINDOW), null);
  assert.equal(geometry.timePercent(iso(7 * H), WINDOW), null);
  assert.equal(geometry.nowPercent(WINDOW, T0 + 1.5 * H), 25);
  assert.equal(geometry.nowPercent(WINDOW, T0 + 7 * H), null);
  assert.deepEqual([0, 1, 4, 5, 9].map((calls) => geometry.intensityLevel(calls, 12)), [0, 1, 1, 2, 3]);
  const quiet = geometry.quietSpan(iso(4 * H), WINDOW, T0 + 5.5 * H);
  assert.ok(Math.abs(quiet.left - 66.667) < 0.01 && Math.abs(quiet.width - 25) < 0.01);
  assert.equal(geometry.quietSpan(iso(4 * H), WINDOW, T0 + 3 * H), null);
  const ticks = geometry.axisTicks(WINDOW);
  assert.ok(ticks.length >= 3 && ticks.length <= 6 && ticks.every(([percent]) => percent >= 0 && percent <= 100));
  assert.deepEqual(geometry.shiftWindow(WINDOW, -1), { start: iso(-6 * H), end: iso(0) });
  assert.deepEqual(geometry.shiftWindow(WINDOW, 1), { start: iso(6 * H), end: iso(12 * H) });
});

const lane = (id, extra = {}) => ({
  agent_id: id, session_id: 's', parent_agent_id: 'leader', kind: 'subagent', title: `title-${id}`,
  title_source: 'dispatch', agent_name: id, agent_type: 'os-builder', harness: 'claude-code', model: 'model-alpha',
  state: 'handed_back', idle_ms: null, last_tool: 'Read', last_tool_running: false, started_at: iso(H),
  last_active_at: iso(2 * H), buckets: [], markers: [], active_ms: 2_700_000, tool_calls: 96, failed_calls: 0,
  output_tokens: 38_000, tokens_metric: 'usage_sum', tokens_measured: true, usage_unmeasurable: null,
  task_ids: [], resume_count: 0, ...extra,
});

test('lanes are ordered as a tree: the leader first, each child under the lane that sent it', () => {
  const lanes = [
    lane('late', { started_at: iso(3 * H) }),
    lane('probe', { parent_agent_id: 'review', started_at: iso(2.5 * H) }),
    lane('review', { started_at: iso(2 * H) }),
    lane('leader', { kind: 'leader', parent_agent_id: null, started_at: iso(0) }),
    lane('orphan', { parent_agent_id: 'not-loaded', started_at: iso(1 * H) }),
  ];
  assert.deepEqual(geometry.laneTree(lanes).map(({ lane: l, depth }) => [l.agent_id, depth]), [
    ['leader', 0], ['orphan', 0], ['review', 0], ['probe', 1], ['late', 0],
  ]);
});

for (const lang of ['zh', 'en']) {
  test(`${lang}: every state reads as icon and text, quiet lanes say for how long`, () => {
    const { t, load } = world(lang);
    const format = load('components/execution/laneFormat.ts');
    const labels = ['running', 'idle', 'handed_back', 'ended_unreported', 'ended'].map((state) =>
      format.laneStateLabel(t, state, 22 * 60_000));
    assert.equal(new Set(labels).size, 5);
    assert.equal(labels[1], t.execution.stateIdle(22));
    const { LaneStateBadge } = load('components/execution/LaneStateBadge.tsx');
    const markup = renderToStaticMarkup(React.createElement(LaneStateBadge, { state: 'ended_unreported', idleMs: null }));
    assert.match(markup, /data-icon="XCircle"/);
    assert.ok(markup.includes(t.execution.stateEndedUnreported) && markup.includes('text-destructive-ink'));
    assert.equal(format.laneOutput(t, { output_tokens: 1200, tokens_measured: true, state: 'running' }), '≈1.2K');
    assert.equal(format.laneOutput(t, { output_tokens: 0, tokens_measured: true, state: 'handed_back' }), '0');
    assert.equal(format.laneOutput(t, { output_tokens: null, tokens_measured: false, state: 'ended' }), t.execution.notMeasured);
  });

  test(`${lang}: a lane without measured usage says why, and shows no 0`, () => {
    const reasonShown = (unmeasurable) => {
      const detail = {
        lane: lane('refused', { state: 'ended' }), window: WINDOW, dispatch: null, handback: null, segments: [],
        memo_calls: 0, report_calls: 0, complete: true,
        usage: { tokens_metric: 'usage_sum', output_tokens: 0, input_tokens: 0, cache_creation_tokens: 0,
          cache_read_tokens: 0, reasoning_output_tokens: null, measured_at: null, source: null, unmeasurable, ctx_pct: null },
      };
      const { t, load } = world(lang, {
        '@/api/execution': { useLaneDetail: () => ({ data: detail, isLoading: false }) },
        '@/api/activities': { useAgentActivities: () => ({ data: { data: [] } }) },
        '@/components/agents/ToolCallStatus': {}, '@/components/shared/ContextWatermarkBar': {},
      });
      const { LaneDetailDrawer } = load('components/execution/LaneDetailDrawer.tsx');
      const html = renderToStaticMarkup(React.createElement(LaneDetailDrawer, { agentId: 'refused', onClose: () => {} }));
      assert.equal(html.split(`<dd>${t.execution.notMeasured}</dd>`).length - 1, 4, 'none of the four layers reads as 0');
      const [, hint, line] = html.match(/<p class="text-warning-ink"(?: title="([^"]*)")?>([^<]*)<\/p>/);
      return [line, hint];
    };
    const { t } = world(lang);
    const reasons = t.execution.unmeasuredReasons;
    const said = (name) => t.execution.unattributedReason(name);
    assert.deepEqual(reasonShown('codex_parser_rejected:identity_mismatch')[0], said(reasons.parserRejected('identity_mismatch')));
    assert.deepEqual(reasonShown('codex_rollout_not_found')[0], said(reasons.rolloutNotFound));
    assert.deepEqual(reasonShown('no_usage_lines')[0], said(reasons.noUsageLines));
    assert.ok(reasonShown('api_error_only')[1], 'the hint is on the line');
    // A reason newer than this page is shown as it is written.
    assert.deepEqual(reasonShown('brand_new_reason'), [said('brand_new_reason'), undefined]);
  });

  test(`${lang}: the timeline draws buckets, marks, quiet stretches, now and workflow runs`, () => {
    const { t, load } = world(lang);
    const { LaneTimeline } = load('components/execution/LaneTimeline.tsx');
    const lanes = [
      lane('leader', { kind: 'leader', parent_agent_id: null, title: 'Leader', state: 'running', started_at: iso(0),
        buckets: [[0, 4, 0], [36, 12, 0]], markers: [{ at: iso(2 * H), kind: 'compact' }] }),
      lane('builder', { buckets: [[12, 6, 1]], resume_count: 1, markers: [
        { at: iso(H), kind: 'dispatch' }, { at: iso(1.5 * H), kind: 'handback' }, { at: iso(1.6 * H), kind: 'wake' },
        { at: iso(2 * H), kind: 'handback' }] }),
      lane('probe', { parent_agent_id: 'builder', started_at: iso(1.2 * H), title_source: 'dispatch_time_paired' }),
      lane('quiet', { state: 'idle', idle_ms: 22 * 60_000, last_active_at: iso(4 * H), started_at: iso(3 * H),
        output_tokens: null, tokens_measured: false, title_source: 'agent_name', title: 'quiet' }),
    ];
    const render = (nowMs) => renderToStaticMarkup(React.createElement(LaneTimeline, {
      lanes, window: WINDOW, nowMs, onSelect: () => {},
      workflowRuns: [{ wf_id: 'wf_old', name: 'old run', status: 'completed', started_at: iso(0.5 * H),
        completed_at: iso(H), agent_count: 4, tokens_metric: 'ctx_last' }],
    }));
    const html = render(T0 + 5 * H);
    assert.ok(html.indexOf('title-builder') < html.indexOf('title-probe') && html.indexOf('title-probe') < html.indexOf('>quiet<'));
    assert.ok(html.includes('↳') && html.includes(t.execution.dispatchedBy('title-builder')));
    assert.ok(html.includes('left:50%'), 'bucket 36 of 72 starts half-way');
    for (const label of [t.execution.legendDispatch, t.execution.legendWake, t.execution.legendHandback,
      t.execution.legendCompact, t.execution.legendFailed, t.execution.legendQuiet]) {
      assert.ok(html.includes(`aria-label="${label}"`), label);
    }
    assert.ok(html.includes(t.execution.stateIdle(22)) && html.includes(t.execution.notMeasured));
    assert.ok(html.includes(t.execution.pairedByTime) && html.includes(t.execution.titleFromName));
    assert.ok(html.includes(t.execution.resumed(1)) && html.includes('38.0K'));
    assert.ok(html.includes('href="/workflows/wf_old"') && html.includes(t.execution.metricNames.ctx_last));
    assert.match(html, /border-dashed/, 'now line inside the window');
    assert.doesNotMatch(render(T0 + 9 * H).split(t.execution.legendQuiet)[0], /w-px border-l border-dashed/,
      'no now line when the window is in the past');
  });
}
