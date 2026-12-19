// The watermark bar colours by the reuse tier the API sends (ctx_tier) and holds no
// threshold of its own: the two lines live in the backend (hook_core) alone.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';

const require = createRequire(import.meta.url);
const ts = require('typescript');
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');

const BAR_SOURCE = new URL('../src/components/shared/ContextWatermarkBar.tsx', import.meta.url);

function compile(url, mocks = {}) {
  const code = ts.transpileModule(readFileSync(url, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  const exports = {};
  new Function('require', 'exports', code)((name) => mocks[name] ?? require(name), exports);
  return exports;
}

const cn = (...names) => names.filter(Boolean).join(' ');
// The real Progress, so the indicator class is the one the page draws.
const progress = compile(new URL('../src/components/ui/progress.tsx', import.meta.url), { '@/lib/utils': { cn } });
const { ContextWatermarkBar } = compile(BAR_SOURCE, {
  '@/components/ui/progress': progress,
  '@/components/shared/MetricBadge': { MetricBadge: () => null },
  '@/i18n': { useT: () => ({ contextWatermark: {
    label: 'Context Watermark', tooltip: (pct, tokens) => `Context watermark ${pct}% (~${tokens} tokens)`,
  } }) },
});

function render(watermark) {
  return renderToStaticMarkup(React.createElement(ContextWatermarkBar, { watermark }));
}

/** The indicator's class list and the percentage's class list of a rendered bar. */
function colours(markup) {
  const indicator = /role="progressbar"[^>]*><div class="([^"]*)"/.exec(markup);
  const percent = /<span class="([^"]*)">[\d.]+%<\/span>/.exec(markup);
  assert.ok(indicator && percent, `no bar in ${markup}`);
  return { bar: indicator[1], text: percent[1] };
}

test('each tier the API sends has its own colour, whatever the percentage', () => {
  // The same 52.3% under the three tiers: the colour follows the tier, not the share
  // of the window (a 1M window puts 400k at 40% and 600k at 60%).
  const seen = new Map();
  for (const [tier, bar] of [['reuse', 'bg-success'], ['small_only', 'bg-warning'], ['handoff', 'bg-destructive']]) {
    const markup = render({ ctx_pct: 52.3, ctx_tokens: 523_000, ctx_tier: tier });
    assert.match(markup, new RegExp(`data-ctx-tier="${tier}"`));
    const { bar: barClass, text } = colours(markup);
    assert.ok(barClass.split(' ').includes(bar), `${tier}: ${barClass}`);
    seen.set(tier, text);
  }
  assert.equal(new Set(seen.values()).size, 3, 'the percentage text differs per tier too');
});

test('a row without a tier keeps the neutral bar', () => {
  const { bar, text } = colours(render({ ctx_pct: 90, ctx_tokens: 900_000 }));
  assert.ok(!/bg-(success|warning|destructive)\b/.test(bar), bar);
  assert.equal(text, 'text-muted-foreground');
});

test('nothing measured draws nothing', () => {
  assert.equal(render({ ctx_pct: null, ctx_tokens: null, ctx_tier: null }), '');
  assert.equal(render({}), '');
});

test('the bar holds no threshold: no comparison against a number', () => {
  const source = readFileSync(BAR_SOURCE, 'utf8');
  assert.doesNotMatch(source, /[<>]=?\s*\d/);
});
