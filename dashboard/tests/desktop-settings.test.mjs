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

test('Claude Code connection preview shows the server summary and each kept file once in both languages', () => {
  // Given a Claude Code folder can be connected and has files to add and preserve
  // When I open Settings
  // Then the preview shows one summary and lists the preserved paths before Connect
  const summary = '会添加 8 条命令、4 个技能、8 个 agent 模板和 loop.md。';
  const kept = ['commands/os-help.md', 'skills/os-workflow/SKILL.md'];
  for (const [language, previewLabel, keptLabel, connectLabel] of [
    ['zh', '文件变更预览', '保留的文件', '连接'],
    ['en', 'File changes preview', 'Files kept', 'Connect'],
  ]) {
    const html = renderDesktop(desktopStatus({
      hosts: [adapterResult('cc', claudeFolder, { changes: [summary], kept })],
    }), language);
    assert.ok(html.includes(previewLabel));
    assert.ok(html.includes(keptLabel));
    assert.equal(html.split(summary).length - 1, 1);
    for (const path of kept) {
      assert.equal(html.split(path).length - 1, 1);
      assert.ok(html.indexOf(path) < html.indexOf(`>${connectLabel}</button>`));
    }
    assert.equal(html.match(/<li\b/g)?.length, kept.length);
  }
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

test('a connected Claude Code folder can repair incomplete files or disconnect', () => {
  // Given the connection works but the status reports missing files
  // When I open Settings
  // Then I can repair the files or disconnect the folder
  const html = renderDesktop(desktopStatus({
    hosts: [adapterResult('cc', claudeFolder, {
      provider: 'package', reason: 'assets_incomplete', changes: ['会添加 1 条命令。'],
    })],
  }));
  assert.match(html, />Repair<\/button>/);
  assert.match(html, />Disconnect<\/button>/);
  assert.doesNotMatch(html, />Connect<\/button>/);
});

test('a connected Claude Code folder with unchanged assets offers only Check and Disconnect', () => {
  const html = renderDesktop(desktopStatus({
    hosts: [adapterResult('cc', claudeFolder, { provider: 'package' })],
  }));
  assert.match(html, />Check<\/button>/);
  assert.match(html, />Disconnect<\/button>/);
  assert.doesNotMatch(html, /File changes preview|Files kept|>Repair<\/button>/);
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

function loginSetting(state, language = 'en') {
  const resident = {
    enabled: true, available: true, registered: true, running: true, paused: false,
    reason: 'running', message: '登录保活正在运行。', ...state,
  };
  const html = renderDesktop(desktopStatus({ resident }), language);
  const setting = html.match(/<section[^>]*aria-labelledby="desktop-resident-label"[^>]*>[\s\S]*?<\/section>/)?.[0];
  assert.ok(setting);
  const control = setting.match(/<[^>]*\brole="switch"[^>]*>/)?.[0];
  assert.ok(control);
  return { control, text: setting.replace(/<[^>]*>/g, ''), setting };
}

test('normal on and off login preferences show only one labeled switch in both languages', () => {
  // Given the desktop service reports a working login item or an on-demand service
  // When I open Settings in Chinese or English
  // Then only the label and the switch show the saved choice
  const off = { enabled: false, registered: false, running: false, reason: 'off', message: '登录保活已关闭，可按需启动。' };
  for (const [language, label] of [['zh', '登录时启动'], ['en', 'Start at login']]) {
    for (const [state, checked] of [[{}, true], [off, false]]) {
      const row = loginSetting(state, language);
      assert.equal(row.text, label);
      assert.match(row.control, /aria-labelledby="desktop-resident-label"/);
      assert.ok(row.control.includes(`aria-checked="${checked}"`));
      assert.doesNotMatch(row.control, /\s(?:disabled=""|aria-disabled="true")/);
      assert.equal((row.setting.match(/role="switch"/g) ?? []).length, 1);
      assert.doesNotMatch(row.setting, /<button\b/);
    }
  }
});

test('login status adds only one translated sentence when the service is unavailable or paused', () => {
  // Given the API returns Chinese diagnostics about the system manager, another installation, or a pause
  // When I open Settings
  // Then the switch shows the saved choice, with one localized sentence and a way to refresh
  const cases = [
    [
      { reason: 'manager_unavailable', available: false, message: '当前系统没有可用的用户服务管理器，仍可按需启动。' },
      'No user service manager is available.', true, true,
    ],
    [
      { reason: 'different_provider', available: false, enabled: false,
        message: '本机服务由其他安装提供。切换到桌面版后可以开启登录保活。' },
      'The local service is provided by another installation.', false, true,
    ],
    [
      { reason: 'paused', paused: true, message: '本机服务已暂停。运行 aiteam service start 后，登录保活也会恢复。' },
      'The local service is paused.', true, false,
    ],
  ];
  for (const [state, message, checked, disabled] of cases) {
    const { control, text, setting } = loginSetting({ registered: false, running: false, ...state });
    assert.ok(control.includes(`aria-checked="${checked}"`), state.reason);
    assert.equal(/\s(?:disabled=""|aria-disabled="true")/.test(control), disabled, state.reason);
    assert.equal(text, `Start at login${message}Refresh status`, state.reason);
    assert.match(setting, />Refresh status<\/button>/);
  }
});
