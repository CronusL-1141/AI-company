// The wake push card on the settings page: one switch per woken host. A host the
// API cannot push to here (no delivery in this build, several workers, a sync
// node...) shows its switch off and disabled with the reason, never "on", and a
// host that runs shows its last day; the copy has both languages.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';

const require = createRequire(import.meta.url);
const ts = require('typescript');
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');

function compile(relative, mocks = {}) {
  const code = ts.transpileModule(readFileSync(new URL(relative, import.meta.url), 'utf8'), {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX,
    },
  }).outputText;
  const exports = {};
  new Function('require', 'exports', code)((name) => mocks[name] ?? require(name), exports);
  return exports;
}

const h = React.createElement;
const cn = (...names) => names.filter(Boolean).join(' ');
const languages = {
  zh: compile('../src/i18n/zh.ts').zh,
  en: compile('../src/i18n/en.ts', { './zh': {} }).en,
};
const passthrough = (tag) => ({ children, render: _render, ...props }) => h(tag, props, children);
const box = passthrough('div');
let language = 'zh';
let status;

const { WakePushCard } = compile('../src/components/settings/WakePushCard.tsx', {
  '@/components/ui/switch': compile('../src/components/ui/switch.tsx', { '@/lib/utils': { cn } }),
  '@/components/desk/Fold': compile('../src/components/desk/Fold.tsx', { '@/lib/utils': { cn }, 'lucide-react': { ChevronRight: () => null } }),
  '@/components/ui/card': Object.fromEntries(
    ['Card', 'CardContent', 'CardHeader', 'CardTitle', 'CardDescription'].map((key) => [key, box]),
  ),
  '@/components/ui/label': { Label: passthrough('label') },
  '@/components/ui/badge': { Badge: passthrough('span') },
  '@/api/wakePush': {
    useWakePush: () => ({ data: status, isError: false }),
    useSetWakePush: () => ({ mutate: () => {}, isPending: false, isError: false }),
  },
  '@/i18n': { useT: () => languages[language] },
});

const host = (overrides) => ({
  enabled: true, available: true, unavailable_reason: '', live: true, attempts_24h: 0,
  stages_24h: {}, reasons_24h: {}, health: 'idle', ...overrides,
});

function render(lang, hosts) {
  language = lang;
  status = { hosts, changes: [], window_hours: 24 };
  return renderToStaticMarkup(h(WakePushCard));
}

function switchOf(html, hostId) {
  const tag = [...html.matchAll(/<[^>]*role="switch"[^>]*>/g)].map((match) => match[0])
    .find((candidate) => candidate.includes(`aria-labelledby="wake-push-${hostId}"`));
  assert.ok(tag, `no switch for ${hostId}`);
  return tag;
}

for (const lang of ['zh', 'en']) {
  test(`${lang}: without a delivery for the host, the switch is off, disabled, and says why`, () => {
    const t = languages[lang].wakePush;
    const html = render(lang, {
      'claude-code': host({ available: false, unavailable_reason: 'no_transport', live: false }),
      codex: host({ available: false, unavailable_reason: 'no_transport', live: false }),
    });
    for (const id of ['claude-code', 'codex']) {
      const tag = switchOf(html, id);
      assert.match(tag, /aria-checked="false"/);
      assert.match(tag, /aria-disabled="true"/);
    }
    assert.ok(html.includes(t.unavailable(t.reasons.no_transport)));
    assert.ok(!html.includes(t.attempts(0)));
  });

  test(`${lang}: a live host shows its last day and a degraded mark`, () => {
    const t = languages[lang].wakePush;
    const html = render(lang, {
      'claude-code': host({ attempts_24h: 7, health: 'degraded' }),
      codex: host({ enabled: false, live: false }),
    });
    assert.match(switchOf(html, 'claude-code'), /aria-checked="true"/);
    assert.match(switchOf(html, 'codex'), /aria-checked="false"/);
    assert.ok(html.includes(t.attempts(7)) && html.includes(t.degraded) && html.includes(t.off));
    assert.ok(html.includes('/api/channels/wake-deliveries'));
  });
}

test('the English copy uses no em dash', () => {
  assert.ok(!JSON.stringify(languages.en.wakePush).includes('\u2014'));
});
