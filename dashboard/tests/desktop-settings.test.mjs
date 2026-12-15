import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { test } from 'node:test';

const require = createRequire(import.meta.url);
const ts = require('typescript');
const React = require('react');
const { QueryClient, QueryClientProvider } = require('@tanstack/react-query');
const { renderToStaticMarkup } = require('react-dom/server');
const src = fileURLToPath(new URL('../src/', import.meta.url));
const h = React.createElement;

const codexFolder = '/example/config/codex';
const claudeFolder = '/example/config/claude';

function adapterResult(host, root, extra = {}) {
  return {
    host, root, ok: true, reason: '', message: '', provider: 'none', transport: 'none',
    hook_version: '', changed: false, needs_reload: false, changes: [], kept: [], ...extra,
  };
}

function desktopStatus(extra = {}) {
  return {
    installed: true, build_id: 'installed-build', running_build: 'running-build',
    command: '/example/bin/aiteam-app', cli: '/example/bin/aiteam', message: '',
    hosts: [
      adapterResult('cc', claudeFolder),
      adapterResult('codex', codexFolder),
    ], ...extra,
  };
}

function renderDesktop(status, language = 'en') {
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: 30_000 } } });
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
    const fetch = async () => assert.fail('Static settings rendering must not send requests');
    new Function('require', 'exports', 'fetch', 'window', outputText)((name) => {
      if (name === '@/i18n') return { useT: () => load('i18n/' + language)[language] };
      if (name === '@tanstack/react-query') return {
        ...require(name),
        useQuery: (options) => require(name).useQuery({ ...options, initialData: status }),
      };
      if (name.startsWith('@/')) return load(name);
      return require(name);
    }, exports, fetch, { location: { host: 'dashboard-fixture.invalid' } });
    return exports;
  }

  const { DesktopSettingsCard } = load('components/settings/DesktopSettingsCard');
  return renderToStaticMarkup(h(QueryClientProvider, { client }, h(DesktopSettingsCard)));
}

test('an installed package shows the installed build, actual service build, and selected configuration separately', () => {
  // Given an installed build, an older running build, and two default candidates
  // When I open Settings
  // Then I can read each build, and the default Claude Code folder has Connect but no Disconnect
  const html = renderDesktop(desktopStatus());
  assert.match(html, /Installed build[\s\S]*installed-build/);
  assert.match(html, /Running service build[\s\S]*running-build/);
  assert.match(html, /\/example\/bin\/aiteam-app/);
  assert.match(html, /\/example\/bin\/aiteam/);
  assert.match(html, /Claude Code/);
  assert.match(html, /Codex/);
  assert.match(html, /\/example\/config\/claude/);
  assert.match(html, />Connect<\/button>/);
  assert.doesNotMatch(html, />Disconnect<\/button>/);
  assert.doesNotMatch(html, /role="switch"/);
});

test('an absent desktop package leaves other settings with no desktop actions', () => {
  // Given the existing API reports there is no desktop package
  // When I open Settings
  // Then the desktop section contributes no controls
  assert.equal(renderDesktop(desktopStatus({ installed: false })), '');
});

test('a desktop API that supplies no status leaves other settings usable', () => {
  // Given an older API without the desktop endpoint
  // When I open Settings
  // Then no desktop controls appear
  assert.equal(renderDesktop(undefined), '');
});

test('an unavailable package with a diagnosis exposes retry and no host actions', () => {
  const html = renderDesktop(desktopStatus({ installed: false, message: 'The installed app directory is missing.' }));
  assert.match(html, /role="alert"[^>]*>The installed app directory is missing\./);
  assert.match(html, />Retry<\/button>/);
  assert.doesNotMatch(html, />(Check|Connect|Disconnect|Repair)<\/button>/);
});

test('a verified managed configuration exposes Disconnect and shows that the host needs reconnecting', () => {
  // Given the selected Claude Code installation is configured and needs reload
  // When I view desktop settings
  // Then I see Disconnect as well as a separate reconnect notice
  const html = renderDesktop(desktopStatus({
    hosts: [
      adapterResult('cc', claudeFolder, { provider: 'package', transport: 'stdio', needs_reload: true }),
      adapterResult('cc', '/example/config/claude-secondary'),
    ],
  }), 'zh');
  assert.match(html, /桌面版/);
  assert.match(html, /断开连接<\/button>/);
  assert.match(html, /重新连接|重开/);
  assert.match(html, /\/example\/config\/claude-secondary/);
});

test('an interrupted adapter operation offers Check and preserves the reported reason', () => {
  // Given an unverified Claude Code configuration with an interrupted operation
  // When I view desktop settings
  // Then I see the problem and can check again
  const html = renderDesktop(desktopStatus({
    hosts: [
      adapterResult('cc', claudeFolder, {
        provider: 'package', ok: false, reason: 'pending_operation',
        message: 'Recover the interrupted operation from the desktop command.',
      }),
    ],
  }));
  assert.match(html, /Recover the interrupted operation/);
  assert.match(html, />Check<\/button>/);
  assert.doesNotMatch(html, />(Disconnect|Repair|Connect)<\/button>/);
});

test('a skipped registered configuration offers Forget with the affected path', () => {
  // Given the selected registration still exists locally but its configuration root is no longer usable
  // When I open Settings
  // Then I can see which folder was skipped and choose to forget that connection
  for (const [reason, ok, message] of [
    ['root_unavailable', false, `Folder unavailable: ${claudeFolder}`],
    ['root_replaced', true, `Folder replaced: ${claudeFolder}`],
  ]) {
    const html = renderDesktop(desktopStatus({
      hosts: [adapterResult('cc', claudeFolder, { provider: 'package', skipped: true, reason, ok, message })],
    }));
    assert.ok(html.includes(message), reason);
    assert.match(html, />Forget this connection<\/button>/);
    assert.doesNotMatch(html, />(Disconnect|Repair|Connect)<\/button>/);
    assert.match(html, />Check<\/button>/);
  }
});

test('missing unregistered folders and user configuration conflicts offer no disposition', () => {
  for (const [provider, reason, skipped] of [
    ['unknown', 'root_unavailable', undefined],
    ['package', 'cc_user_modified', true],
  ]) {
    const html = renderDesktop(desktopStatus({
      hosts: [adapterResult('cc', claudeFolder, { provider, ok: false, skipped, reason, message: 'Check this folder.' })],
    }));
    assert.doesNotMatch(html, /Forget this connection|Disconnect without restoring/);
    assert.match(html, /Check this folder\./);
  }
});

test('desktop settings show the saved login preference and observed service status separately', () => {
  // Given the installed desktop reports the saved choice and the actual manager status
  // When I open Settings
  // Then the switch reflects my choice, and the status tells me what the manager is doing
  const cases = [
    [{ running: true }, 'Managed service is running.', true, false],
    [{}, 'Registered for login. The managed service is not ready.', true, false],
    [{ running: false, paused: true }, 'Login keep-alive is paused.', true, false],
    [{ registered: false }, 'Login keep-alive is not registered.', true, false],
    [{ enabled: false, registered: false }, 'The service starts on demand.', false, false],
    [{ available: false, registered: false, reason: 'manager_unavailable' },
      'No user service manager is available. You can still start the service on demand.', true, true],
  ];
  for (const [state, status, checked, disabled] of cases) {
    const resident = {
      enabled: true, available: true, registered: true, running: false, paused: false,
      reason: '', message: '', ...state,
    };
    const html = renderDesktop(desktopStatus({ resident }));
    const control = html.match(/<[^>]*\brole="switch"[^>]*>/)?.[0];
    assert.ok(control, status);
    assert.ok(control.includes(`aria-checked="${checked}"`), status);
    assert.equal(/\s(?:disabled=""|aria-disabled="true")/.test(control), disabled, status);
    assert.ok(html.includes(status), status);
    assert.equal(html.includes('Managed service is running.'), resident.running, status);
    if (!resident.available) assert.doesNotMatch(html, /Login keep-alive is not registered/);
    assert.match(html, /Keep the local service running after login/);
    assert.match(html, /Closing the desktop window leaves the service running/);
    assert.match(html, />Refresh status<\/button>/);
  }
});
