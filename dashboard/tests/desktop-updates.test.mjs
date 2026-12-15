import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { test } from 'node:test';
import { release, tag } from './desktop-updates-fixture.mjs';

const require = createRequire(import.meta.url);
const ts = require('typescript');
const React = require('react');
const { QueryClient, QueryClientProvider } = require('@tanstack/react-query');
const { renderToStaticMarkup } = require('react-dom/server');
const src = fileURLToPath(new URL('../src/', import.meta.url));

function sourceModules(desktop, language) {
  const modules = new Map();
  function load(modulePath) {
    const base = resolve(src, modulePath.replace(/^@\//, ''));
    const file = ['.tsx', '.ts'].map((suffix) => base + suffix).find(existsSync);
    assert.ok(file, `Missing source: ${modulePath}`);
    if (modules.has(file)) return modules.get(file);
    const source = readFileSync(file, 'utf8').replaceAll('import.meta.env', '({})');
    const { outputText } = ts.transpileModule(source, {
      compilerOptions: {
        module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX,
      },
    });
    const exports = {};
    modules.set(file, exports);
    const fetch = () => assert.fail('Opening Settings must not check for a release');
    new Function('require', 'exports', 'fetch', 'window', outputText)((name) => {
      if (name === '@/i18n') return { useT: () => load('i18n/' + language)[language] };
      if (name === '@tanstack/react-query') return {
        ...require(name),
        useQuery: (options) => require(name).useQuery({ ...options, initialData: desktop }),
      };
      if (name.startsWith('@/')) return load(name);
      return require(name);
    }, exports, fetch, { location: { host: 'dashboard-fixture.invalid' } });
    return exports;
  }

  return load;
}

function renderSettings(installed, language = 'en') {
  const desktop = {
    installed, target: 'aarch64-apple-darwin', build_id: 'fixture', running_build: 'fixture',
    command: '', cli: '', message: '', hosts: [],
  };
  const client = new QueryClient();
  const load = sourceModules(desktop, language);
  const { DesktopSettingsCard } = load('components/settings/DesktopSettingsCard');
  return renderToStaticMarkup(
    React.createElement(QueryClientProvider, { client }, React.createElement(DesktopSettingsCard)),
  );
}

test('an installed desktop offers a manual check before contacting the release endpoint', () => {
  // Given the desktop app is installed
  // When I open general settings
  // Then I can start a check and no release request or download has started
  const html = renderSettings(true);
  assert.match(html, />Check for updates<\/button>/);
  assert.doesNotMatch(html, /href="https:\/\/github\.com/);
});

test('the update check is translated and appears only for installed desktop packages', () => {
  assert.match(renderSettings(true, 'zh'), />检查更新<\/button>/);
  assert.doesNotMatch(renderSettings(false), /Check for updates/);
});

test('official packages retain both Linux choices and match each actual installed target', () => {
  const { desktopRelease } = sourceModules()('components/settings/desktopRelease');
  const expected = {
    'aarch64-apple-darwin': ['macos-arm64'], 'x86_64-apple-darwin': ['macos-x64'],
    'x86_64-pc-windows-msvc': ['windows-x64'], 'x86_64-unknown-linux-gnu': ['linux-deb', 'linux-rpm'],
    'aarch64-unknown-linux-gnu': [],
  };
  for (const [target, platforms] of Object.entries(expected)) {
    const { downloads, notes } = desktopRelease(release, target);
    assert.deepEqual(downloads.map(({ url }) => url), Object.values(release.desktop_downloads));
    assert.deepEqual(downloads.filter(({ matches }) => matches).map(({ platform }) => platform), platforms);
    assert.equal(notes, tag);
  }
});

test('expired and older responses link to official release notes without offering an installer', () => {
  const { desktopRelease } = sourceModules()('components/settings/desktopRelease');
  for (const response of [
    { ...release, stale: true }, { ...release, status: 'ahead' }, { ...release, status: 'up_to_date' },
    { ...release, desktop_downloads: undefined }, { ...release, desktop_downloads: null },
  ]) {
    assert.deepEqual(desktopRelease(response), { version: '2.4.0', notes: tag, downloads: [] });
  }
});

test('download and release links must match the public repository, version and expected artifact name', () => {
  const { desktopRelease } = sourceModules()('components/settings/desktopRelease');
  const downloads = Object.values(release.desktop_downloads);
  const response = {
    ...release,
    desktop_downloads: {
      'macos-arm64': downloads[0].replace('github.com', 'github.com.example.invalid'),
      'macos-x64': downloads[1].replace('v2.4.0', 'v2.3.0'),
      'windows-x64': downloads[2].replace('-setup', ''),
      'linux-deb': downloads[3] + '?token=fixture',
      'linux-rpm': downloads[4].replace('AI-company', 'other-repository'),
    },
  };
  assert.deepEqual(desktopRelease(response), { version: '2.4.0', notes: tag, downloads: [] });
  for (const release_url of [tag.replace('/v2.4.0', '/v2.3.0'), tag.replace('/tag/', '/tag/preview-'), tag + '#fragment']) {
    assert.deepEqual(desktopRelease({ ...release, release_url }), { version: '2.4.0', notes: undefined, downloads: [] });
  }
  assert.equal(desktopRelease({ ...release, latest_version: '2.4.0\n' }), undefined);
});
