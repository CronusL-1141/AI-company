// The dark-mode switch on the settings page has no reader yet: no theme code
// listens to it. Until semantic colors exist it stays disabled and the page
// says why, in both languages, instead of offering a toggle that does nothing.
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
const LanguageContext = React.createContext(null);

const { SettingsPage } = compile('../src/pages/SettingsPage.tsx', {
  // The real Switch, so the disabled state is what the browser receives.
  '@/components/ui/switch': compile('../src/components/ui/switch.tsx', { '@/lib/utils': { cn } }),
  '@/components/ui/card': Object.fromEntries(
    ['Card', 'CardContent', 'CardHeader', 'CardTitle', 'CardDescription'].map((key) => [key, box]),
  ),
  // Every tab panel renders so the general tab is in the markup.
  '@/components/ui/tabs': Object.fromEntries(
    ['Tabs', 'TabsList', 'TabsTrigger', 'TabsContent'].map((key) => [key, box]),
  ),
  '@/components/ui/input': { Input: passthrough('input') },
  '@/components/ui/textarea': { Textarea: passthrough('textarea') },
  '@/components/ui/label': { Label: passthrough('label') },
  '@/components/ui/button': { Button: passthrough('button') },
  '@/components/ui/separator': { Separator: () => h('hr') },
  '@/components/ui/badge': { Badge: passthrough('span') },
  '@/components/ui/select': {
    ...Object.fromEntries(['Select', 'SelectContent', 'SelectItem', 'SelectTrigger'].map((key) => [key, box])),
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
  '@/components/settings/DesktopSettingsCard': { DesktopSettingsCard: () => null },
  '@/components/settings/WakePushCard': { WakePushCard: () => null },
  '@/components/settings/SessionLaunchCard': { SessionLaunchCard: () => null },
  '@/i18n': { LanguageContext, useT: () => languages[language] },
});

function render(lang) {
  language = lang;
  const value = { lang, mode: lang, switchLang: () => {}, isLoading: false, isSaving: false, error: null };
  return renderToStaticMarkup(h(LanguageContext.Provider, { value }, h(SettingsPage)));
}

const escape = (text) => text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

/** The id of the element whose whole text is `text`. */
function idOf(html, tag, text) {
  const match = new RegExp(`<${tag}[^>]*id="([^"]+)"[^>]*>${escape(text)}</${tag}>`).exec(html);
  assert.ok(match, `no <${tag}> with an id reads: ${text}`);
  return match[1];
}

/** The opening tag of the dark-mode switch: named by its visible label, described by the hint. */
function darkModeSwitch(html, label, hint) {
  const labelId = idOf(html, 'label', label);
  const hintId = idOf(html, 'p', hint);
  const switchTag = [...html.matchAll(/<[^>]*role="switch"[^>]*>/g)]
    .map((match) => match[0])
    .find((tag) => tag.includes(`aria-labelledby="${labelId}"`) && tag.includes(`aria-describedby="${hintId}"`));
  assert.ok(switchTag, 'no switch named by the dark-mode label and described by its hint');
  return switchTag;
}

for (const lang of ['zh', 'en']) {
  test(`${lang}: the dark-mode switch is disabled and the page says why`, () => {
    const t = languages[lang].settings;
    const tag = darkModeSwitch(render(lang), t.darkMode, t.darkModeHint);
    assert.match(tag, /aria-disabled="true"/);
    assert.match(tag, /data-disabled=""/);
    assert.match(tag, /aria-checked="false"/);
  });
}

test('the reason replaces the old toggle wording in both languages', () => {
  assert.notEqual(languages.zh.settings.darkModeHint, '切换深色/浅色主题模式');
  assert.notEqual(languages.en.settings.darkModeHint, 'Toggle dark/light theme');
  assert.match(languages.zh.settings.darkModeHint, /深色主题/);
  assert.match(languages.en.settings.darkModeHint, /[Dd]ark mode/);
});
