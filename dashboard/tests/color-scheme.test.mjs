// Light, dark or the system's: the choice in Settings, kept in this browser, decides the scheme of
// every page; until someone chooses, the pages follow the system, also when it changes.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';

const require = createRequire(import.meta.url);
const ts = require('typescript');
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');

const KEY = 'ai-team-os:scheme';
const read = (relative) => readFileSync(new URL(relative, import.meta.url), 'utf8');
const transpile = (relative) => ts.transpileModule(read(relative), { compilerOptions: {
  module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX,
} }).outputText;

/** A browser tab: its storage (shared by the tabs of one browser), the system's scheme, <html>, requests. */
function browser({ systemDark = false, stored, storageFails = false, storage } = {}) {
  const store = storage ?? new Map(stored === undefined ? [] : [[KEY, stored]]);
  const refuse = () => { if (storageFails) throw new Error('storage is disabled'); };
  const localStorage = {
    getItem: (key) => (refuse(), store.has(key) ? store.get(key) : null),
    setItem: (key, value) => (refuse(), store.set(key, String(value))),
    removeItem: (key) => (refuse(), store.delete(key)),
  };
  const system = { matches: systemDark, listeners: new Set() };
  system.addEventListener = (_type, listener) => system.listeners.add(listener);
  system.removeEventListener = (_type, listener) => system.listeners.delete(listener);
  const storageListeners = new Set();
  const requests = [];
  const warnings = [];
  const html = { dataset: {}, setAttribute(name, value) { this.dataset[name.replace(/^data-/, '')] = value; } };
  return {
    store, html, requests, warnings,
    globals: {
      localStorage,
      document: { documentElement: html },
      window: {
        matchMedia: (query) => (assert.equal(query, '(prefers-color-scheme: dark)'), system),
        addEventListener: (type, listener) => type === 'storage' && storageListeners.add(listener),
        removeEventListener: (type, listener) => storageListeners.delete(listener),
      },
      fetch: (url) => { requests.push(url); throw new Error('no request expected'); },
      console: { warn: (message) => warnings.push(message) },
    },
    /** The system switches scheme. */
    turnSystem(dark) {
      system.matches = dark;
      for (const listener of system.listeners) listener();
    },
    /** Another tab of the same browser stored `value`. */
    storedElsewhere(value) {
      store.set(KEY, value);
      for (const listener of storageListeners) listener({ key: KEY });
    },
  };
}

/** Run code as the tab would, with only that tab's globals in reach. */
function run(tab, code, exports = {}) {
  const { localStorage, document, window, fetch, console } = tab.globals;
  new Function('exports', 'localStorage', 'document', 'window', 'fetch', 'console', 'XMLHttpRequest', 'WebSocket', code)(
    exports, localStorage, document, window, fetch, console, undefined, undefined);
  return exports;
}

const BOOT = read('../index.html').match(/<script>([\s\S]*?)<\/script>/)[1];
const SCHEME = transpile('../src/lib/scheme.ts');

/** The page loads: the boot script paints the first frame, then the app keeps following. */
function load(tab) {
  run(tab, BOOT);
  const firstPaint = tab.html.dataset.scheme;
  const scheme = run(tab, SCHEME);
  const stop = scheme.followScheme();
  return { firstPaint, scheme, stop };
}

test('with nothing chosen, the page opens in the scheme the system asks for', () => {
  for (const systemDark of [true, false]) {
    const tab = browser({ systemDark });
    const { firstPaint, scheme } = load(tab);
    const expected = systemDark ? 'dark' : 'light';
    assert.equal(firstPaint, expected);
    assert.equal(tab.html.dataset.scheme, expected);
    assert.equal(scheme.currentSchemeChoice(), 'system');
  }
});

test('a choice of light or dark wins over the system and survives a reload', () => {
  for (const [systemDark, choice] of [[true, 'light'], [false, 'dark']]) {
    const tab = browser({ systemDark });
    const { scheme, stop } = load(tab);
    scheme.chooseScheme(choice);
    assert.equal(tab.html.dataset.scheme, choice, 'shown at once');
    stop();
    // Reload: a new page in the same browser.
    const again = browser({ systemDark, storage: tab.store });
    const reloaded = load(again);
    assert.equal(reloaded.firstPaint, choice, 'the first frame is already in it');
    assert.equal(reloaded.scheme.currentSchemeChoice(), choice);
  }
  // Back to the system's: nothing stays stored.
  const tab = browser({ systemDark: true, stored: 'light' });
  load(tab).scheme.chooseScheme('system');
  assert.equal(tab.html.dataset.scheme, 'dark');
  assert.equal(tab.store.has(KEY), false);
});

test('following the system, the page changes when the system does; a fixed choice does not', () => {
  const following = browser({ systemDark: false });
  load(following);
  following.turnSystem(true);
  assert.equal(following.html.dataset.scheme, 'dark');
  following.turnSystem(false);
  assert.equal(following.html.dataset.scheme, 'light');

  for (const choice of ['light', 'dark']) {
    const fixed = browser({ systemDark: choice === 'light', stored: choice });
    load(fixed);
    fixed.turnSystem(choice !== 'light');
    assert.equal(fixed.html.dataset.scheme, choice);
  }

  // A choice made in another tab reaches this one too.
  const tab = browser({ systemDark: false });
  load(tab);
  tab.storedElsewhere('dark');
  assert.equal(tab.html.dataset.scheme, 'dark');
});

test('the boot script in index.html and the page code decide alike', () => {
  const cases = [undefined, 'system', 'light', 'dark', 'sepia'].flatMap((stored) => [
    { stored }, { stored, storageFails: true },
  ]);
  for (const { stored, storageFails } of cases) {
    for (const systemDark of [true, false]) {
      const tab = browser({ systemDark, stored, storageFails });
      const { firstPaint } = load(tab);
      assert.equal(firstPaint, tab.html.dataset.scheme, JSON.stringify({ stored, storageFails, systemDark }));
    }
  }
  // Without storage a choice still holds until the page closes, and the console says why it will not last.
  const tab = browser({ systemDark: false, storageFails: true });
  load(tab).scheme.chooseScheme('dark');
  assert.equal(tab.html.dataset.scheme, 'dark');
  assert.equal(tab.warnings.length, 2, 'one for the read, one for the write');
});

test('changing the scheme fetches nothing', () => {
  const tab = browser({ systemDark: false });
  const { scheme } = load(tab);
  scheme.chooseScheme('dark');
  tab.turnSystem(true);
  scheme.chooseScheme('system');
  tab.turnSystem(false);
  assert.deepEqual(tab.requests, []);
});

/** Settings, with the scheme module of `tab` behind the appearance control. */
function settings(lang, tab) {
  const h = React.createElement;
  const passthrough = (tag) => ({ children, render: _render, ...props }) => h(tag, props, children);
  const box = passthrough('div');
  let select;
  const compile = (relative, mocks = {}) => {
    const exports = {};
    new Function('require', 'exports', transpile(relative))((name) => mocks[name] ?? require(name), exports);
    return exports;
  };
  const languages = { zh: compile('../src/i18n/zh.ts').zh, en: compile('../src/i18n/en.ts', { './zh': {} }).en };
  const scheme = load(tab).scheme;
  const LanguageContext = React.createContext(null);
  const { SettingsPage } = compile('../src/pages/SettingsPage.tsx', {
    '@/components/ui/card': Object.fromEntries(['Card', 'CardContent', 'CardHeader', 'CardTitle', 'CardDescription'].map((key) => [key, box])),
    '@/components/ui/tabs': Object.fromEntries(['Tabs', 'TabsList', 'TabsTrigger', 'TabsContent'].map((key) => [key, box])),
    '@/components/ui/input': { Input: passthrough('input') },
    '@/components/ui/textarea': { Textarea: passthrough('textarea') },
    '@/components/ui/label': { Label: passthrough('label') },
    '@/components/ui/button': { Button: passthrough('button') },
    '@/components/ui/separator': { Separator: () => h('hr') },
    '@/components/ui/badge': { Badge: passthrough('span') },
    '@/components/ui/select': {
      Select: ({ value, onValueChange, children }) => {
        if (React.Children.toArray(children).some((child) => child.props?.['aria-labelledby'] === 'scheme-label')) {
          select = { value, onValueChange };
        }
        return h('div', { 'data-value': value }, children);
      },
      SelectTrigger: passthrough('button'),
      SelectContent: box,
      SelectItem: ({ value, children }) => h('option', { value }, children),
      SelectValue: () => null,
    },
    '@/components/shared/ModelSelect': { ModelSelect: box },
    '@/api/teamTemplates': { useTeamTemplates: () => ({ data: [], isLoading: false }) },
    '@/api/models': {
      useAvailableModels: () => ({ data: { data: [] } }),
      useDefaultModel: () => ({ data: { data: { model: '' } } }),
      useSetDefaultModel: () => ({ mutate: () => {}, isSuccess: false }),
    },
    '@/api/health': { useApiVersion: () => ({ isLoading: false, data: { version: '0.0.0' } }) },
    '@/components/desk/Fold': { FoldBox: box, FoldToggle: passthrough('button') },
    '@/components/settings/ServiceFacts': { ServiceFacts: () => null },
    '@/components/settings/DesktopSettingsCard': { DesktopSettingsCard: () => null },
    '@/components/settings/WakePushCard': { WakePushCard: () => null },
    '@/components/settings/SessionLaunchCard': { SessionLaunchCard: () => null },
    '@/i18n': { LanguageContext, useT: () => languages[lang] },
    // The store as the browser sees it; React's server render would only see the default.
    '@/hooks/useScheme': { useSchemeChoice: () => [scheme.currentSchemeChoice(), scheme.chooseScheme] },
    '@/lib/scheme': scheme,
  });
  const value = { lang, mode: lang, switchLang: () => {}, isLoading: false, isSaving: false, error: null };
  const html = renderToStaticMarkup(h(LanguageContext.Provider, { value }, h(SettingsPage)));
  return { html, select, text: languages[lang].settings };
}

for (const lang of ['zh', 'en']) {
  test(`${lang}: Settings offers follow system, light and dark, showing the current choice`, () => {
    const tab = browser({ systemDark: false, stored: 'dark' });
    const { html, select, text } = settings(lang, tab);
    assert.match(html, new RegExp(`<label id="scheme-label">${text.appearance}</label>`));
    assert.match(html, /<button[^>]*aria-labelledby="scheme-label"[^>]*aria-describedby="scheme-hint"/);
    assert.match(html, new RegExp(`<p id="scheme-hint"[^>]*>${text.schemeHint}</p>`));
    assert.ok(select, 'one select is named by the appearance label');
    assert.equal(select.value, 'dark');
    const options = [...html.matchAll(/<option value="(system|light|dark)">([^<]+)<\/option>/g)].map((match) => [match[1], match[2]]);
    assert.deepEqual(options, [['system', text.schemeSystem], ['light', text.schemeLight], ['dark', text.schemeDark]]);
    // Picking one there changes the page.
    select.onValueChange('light');
    assert.equal(tab.html.dataset.scheme, 'light');
    assert.equal(tab.store.get(KEY), 'light');
  });
}
