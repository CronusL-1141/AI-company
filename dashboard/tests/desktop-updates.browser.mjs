// Arguments: isolated Dashboard build, installed Playwright module, headless Chromium executable.
import assert from 'node:assert/strict';
import { EventEmitter, once } from 'node:events';
import { stat } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { createServer } from 'node:net';
import { resolve, sep } from 'node:path';
import { release, tag } from './desktop-updates-fixture.mjs';

const [buildDir, driver, executablePath] = process.argv.slice(2);
assert.ok(buildDir && driver && executablePath, 'Build, Playwright and Chromium paths are required');
const build = resolve(buildDir);
const { chromium } = createRequire(import.meta.url)(driver);
const ORIGIN = 'http://dashboard-fixture.invalid';
const RELEASE_PATH = '/api/releases/latest?host=system&installation=unknown';
const DESKTOP_PATH = '/api/settings/desktop';
const RESIDENT_PATH = DESKTOP_PATH + '/resident';
const ADAPTER_PATH = DESKTOP_PATH + '/adapter';
const checkLabels = { en: 'Check for updates', zh: '检查更新' };
const wake = {
  available: true, enabled: false, live: false, health: 'idle',
  unavailable_reason: '', attempts_24h: 0, stages_24h: {}, reasons_24h: {},
};

function apiFixtures(language, desktop) {
  return {
    '/api/settings/desktop': { data: desktop },
    '/api/sync/nodes': { nodes: [], role: 'standalone', node_id: '', center_url: '' },
    '/api/settings/wake-push': {
      hosts: { 'claude-code': wake, codex: wake }, changes: [], window_hours: 24,
    },
    '/api/settings/session-launch': {
      data: {
        agent_enabled: false, available: false, reason: 'platform_unsupported',
        methods: { orca: 'platform_unsupported', terminal: null, manual: null }, counts_24h: {},
      },
    },
    '/api/settings/language': { mode: language, effective: language, source: 'dashboard' },
    '/api/notices/summary': { notices: 0, briefings: 0, tasks: 0, total: 0, top: null },
    '/api/models/default': { data: { model: '' } },
    '/api/health': { status: 'healthy', version: '2.3.0' },
  };
}

async function fixture(browser, { language = 'en', width = 1440, desktop = {}, adapter } = {}) {
  const context = await browser.newContext({
    serviceWorkers: 'block', viewport: { width, height: 960 }, locale: language === 'en' ? 'en-US' : 'zh-CN',
  });
  const responses = apiFixtures(language, {
    installed: true, target: 'aarch64-apple-darwin', build_id: 'fixture', running_build: 'fixture',
    command: '', cli: '', message: '', hosts: [], ...desktop,
  });
  const requests = [];
  const unexpected = [];
  const pending = [];
  const loginChanges = [];
  const adapterRequests = [];
  const responsesHeld = new EventEmitter();
  await context.routeWebSocket('**/*', () => {});
  await context.route('**/*', async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const loginChange = url.pathname === RESIDENT_PATH && request.method() === 'POST' && desktop.resident;
    const adapterAction = url.pathname === ADAPTER_PATH && request.method() === 'POST' && adapter;
    if (url.origin !== ORIGIN || (request.method() !== 'GET' && !loginChange && !adapterAction)) {
      unexpected.push(request.url());
      await route.abort();
      return;
    }
    if (adapterAction) {
      const body = request.postDataJSON();
      adapterRequests.push(body);
      await route.fulfill({ json: { data: adapter(body) } });
      return;
    }
    if (url.pathname === '/api/releases/latest' || loginChange) {
      if (loginChange) loginChanges.push(request.postDataJSON());
      else requests.push(url.pathname + url.search);
      await new Promise((done) => {
        pending.push(async (options) => {
          try {
            if (options) await route.fulfill(options);
            else await route.abort();
          } finally {
            done();
          }
        });
        if (loginChange) responsesHeld.emit('login-change');
      });
      return;
    }
    if (url.pathname.startsWith('/api/')) {
      await route.fulfill({ json: responses[url.pathname] ?? { data: [], items: [], total: 0 } });
      return;
    }
    const asset = url.pathname === '/settings' ? resolve(build, 'index.html')
      : resolve(build, '.' + decodeURIComponent(url.pathname));
    if (asset.startsWith(build + sep) && (await stat(asset).catch(() => null))?.isFile()) {
      await route.fulfill({ path: asset });
    } else {
      await route.fulfill({ status: 204 });
    }
  });
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', (error) => errors.push(error));
  await page.goto(ORIGIN + '/settings');
  const updates = page.getByRole('region', { name: language === 'en' ? 'Desktop updates' : '桌面版更新' });
  const check = updates.getByRole('button', { name: checkLabels[language], exact: true });
  const waitForLoginChange = () => once(responsesHeld, 'login-change', { signal: AbortSignal.timeout(5_000) });
  return {
    context, page, updates, check, requests, unexpected, errors, pending, loginChanges,
    waitForLoginChange, adapterRequests,
  };
}

async function submitLoginChange({ pending, waitForLoginChange }, action) {
  const received = waitForLoginChange();
  await action();
  await received;
  assert.equal(pending.length, 1);
  return pending.shift();
}

async function startCheck({ page, check, updates, requests }, language, count, click) {
  const request = page.waitForRequest((item) => item.url() === ORIGIN + RELEASE_PATH);
  if (click) await click();
  else {
    await check.focus();
    await check.press('Space');
  }
  await request;
  await updates.getByRole('status').getByText(language === 'en' ? 'Checking for updates…' : '正在检查更新…').waitFor();
  await check.locator('xpath=self::button[@disabled]').waitFor();
  assert.deepEqual(requests, Array(count).fill(RELEASE_PATH));
}

async function respond({ pending, updates }, options, text) {
  assert.equal(pending.length, 1);
  await pending.shift()(options);
  await updates.getByRole('status').getByText(text, { exact: true }).waitFor();
}

async function hrefs(updates) {
  return updates.getByRole('link').evaluateAll((links) => links.map((link) => link.href));
}

async function run(browser, description, options, exercise) {
  const environment = await fixture(browser, options);
  try {
    await exercise(environment);
    assert.deepEqual(environment.unexpected, []);
    assert.deepEqual(environment.errors, []);
    assert.deepEqual(environment.pending, []);
    console.log('PASS', description);
  } finally {
    await environment.context.close();
  }
}

const sink = createServer((connection) => connection.destroy());
await new Promise((done) => sink.listen(0, '127.0.0.1', done));
let browser;
try {
  browser = await chromium.launch({
    headless: true, executablePath,
    proxy: { server: `http://127.0.0.1:${sink.address().port}` },
    args: ['--host-resolver-rules=MAP * ~NOTFOUND', '--disable-background-networking',
      '--disable-component-update', '--disable-sync', '--no-first-run'],
  });
  await run(browser, 'manual only, rapid duplicate clicks, ranked Apple Silicon and five downloads', {}, async (env) => {
    const { check, updates, requests, pending } = env;
    await check.waitFor();
    assert.deepEqual(requests, []);
    assert.deepEqual(await hrefs(updates), []);
    await startCheck(env, 'en', 1, () => check.evaluate((button) => { button.click(); button.click(); }));
    assert.equal(pending.length, 1);
    await respond(env, { json: release }, 'Version 2.4.0 is available.');
    assert.deepEqual(await hrefs(updates), [tag, ...Object.values(release.desktop_downloads)]);
    await updates.getByText('Running service version: 2.3.0').waitFor();
    await updates.getByRole('heading', { name: 'Downloads for this installation' }).waitFor();
    await updates.getByText(/service keeps running.*reopen the connected host apps/).waitFor();
    await updates.getByText(/no distribution signature/).waitFor();
    await updates.getByText(/package source and dependencies/).waitFor();
    assert.deepEqual(requests, [RELEASE_PATH]);
  });

  await run(browser, 'Chinese settings at 390 px with both Linux formats highlighted', {
    language: 'zh', width: 390, desktop: { target: 'x86_64-unknown-linux-gnu' },
  }, async (env) => {
    await startCheck(env, 'zh', 1);
    await respond(env, { json: release }, '新版 2.4.0 已发布。');
    const { updates } = env;
    await updates.getByRole('heading', { name: '适用于当前安装的下载' }).waitFor();
    const { desktop_downloads: downloads } = release;
    assert.deepEqual(await hrefs(updates), [
      tag, downloads['linux-deb'], downloads['linux-rpm'], downloads['macos-arm64'],
      downloads['macos-x64'], downloads['windows-x64'],
    ]);
    assert.ok(await updates.evaluate((element) => element.scrollWidth <= element.clientWidth));
  });

  await run(browser, 'expired cache, query failure, previous API, latest, development ahead and legacy metadata', {
    desktop: { target: null },
  }, async (env) => {
    const current = { ...release, desktop_downloads: null };
    const outcomes = [
      [{ json: { ...release, stale: true } },
        'The last check found version 2.4.0. The cached result has expired. Check again to confirm.', [tag]],
      [{ json: { ...current, stale: true, latest_version: null, release_url: null, status: 'unknown' } },
        'Could not check for updates. Try again later.', []],
      [{ status: 500, json: { detail: 'Fixture failure' } }, 'Could not check for updates. Try again later.', []],
      [{ status: 404, json: { detail: 'Not Found' } }, 'This version of the local service does not support checking for updates.', []],
      [{ json: { ...current, status: 'up_to_date', current_version: '2.4.0' } }, 'You’re running the latest release.', [tag]],
      [{ json: { ...current, status: 'ahead', current_version: '2.5.0' } },
        'You’re running a development version ahead of the latest release (2.4.0).', [tag]],
      [{ json: { ...current, desktop_downloads: undefined } }, 'Version 2.4.0 is available.', [tag]],
      [{ json: { ...release, release_url: 'https://example.invalid/release' } }, 'Version 2.4.0 is available.', []],
      [{ json: release }, 'Version 2.4.0 is available.', [tag, ...Object.values(release.desktop_downloads)]],
    ];
    for (const [index, [response, message, links]] of outcomes.entries()) {
      await startCheck(env, 'en', index + 1);
      await respond(env, response, message);
      assert.deepEqual(await hrefs(env.updates), links);
    }
    await env.updates.getByRole('heading', { name: 'All downloads' }).waitFor();
    await env.updates.getByText(/No download could be matched/).waitFor();
  });

  await run(browser, 'source installation leaves desktop update controls hidden', {
    desktop: { installed: false },
  }, async ({ check, page, requests }) => {
    await page.getByRole('tab', { name: 'General', exact: true }).waitFor();
    assert.equal(await check.count(), 0);
    assert.deepEqual(requests, []);
  });

  const defaultRoot = {
    host: 'cc', root: '/fixture/claude', ok: true, reason: '', message: '', provider: 'none',
    transport: 'none', hook_version: '', changed: false, needs_reload: false, changes: [], kept: [],
  };
  const addFiles = '会添加 1 条命令。';
  const keptByStatus = 'commands/os-help.md';
  const keptByCommit = 'skills/os-workflow/SKILL.md';
  const commitChange = 'Claude Code 用户级 MCP';
  const claude = { ...defaultRoot, changes: [addFiles], kept: [keptByStatus] };
  const codex = { ...defaultRoot, host: 'codex', root: '/fixture/codex' };
  const custom = { ...defaultRoot, root: '/fixture/other-claude', changes: [addFiles] };
  await run(browser, 'Claude Code previews status and keeps file names from a successful connection and repair', {
    language: 'zh', width: 390, desktop: { hosts: [claude, codex] },
    adapter: ({ action }) => {
      if (action === 'status') return custom;
      Object.assign(claude, { provider: 'package', transport: 'stdio', reason: '', changes: [] });
      return {
        ...claude, changed: true, needs_reload: true, changes: [commitChange], kept: [keptByStatus, keptByCommit],
      };
    },
  }, async ({ page, adapterRequests }) => {
    const settings = page.getByRole('region', { name: '桌面版与宿主接入' });
    const preview = settings.getByText(addFiles, { exact: true });
    const receiptFile = settings.getByText(keptByCommit, { exact: true });
    const disconnect = settings.getByRole('button', { name: '断开连接', exact: true });
    const repair = settings.getByRole('button', { name: '修复', exact: true });

    // Given the selected Claude Code folder has a file plan and a user file to keep
    await preview.waitFor({ timeout: 5_000 });
    await settings.getByText(keptByStatus, { exact: true }).waitFor();
    assert.equal(await repair.count(), 0);
    assert.deepEqual(adapterRequests, []);

    // When I connect, the refreshed status and the operation receipt share one kept file
    await settings.getByRole('button', { name: '连接', exact: true }).click();
    await disconnect.waitFor();
    // Then the files are listed once each, the old plan disappears, and the receipt's MCP change never becomes a plan
    await receiptFile.waitFor({ timeout: 5_000 });
    assert.equal(await settings.getByText(keptByStatus, { exact: true }).count(), 1);
    assert.equal(await preview.count(), 0);
    assert.equal(await settings.getByText(commitChange, { exact: true }).count(), 0);

    // When a later status reports a missing file, I can repair it without disconnecting
    Object.assign(claude, { reason: 'assets_incomplete', changes: [addFiles] });
    await page.reload();
    await repair.click();
    await repair.waitFor({ state: 'hidden' });
    await receiptFile.waitFor({ timeout: 5_000 });
    await disconnect.waitFor();
    assert.equal(await preview.count(), 0);

    // When I switch to Codex or an unchecked Claude Code folder, the previous folder's files disappear
    await settings.getByLabel('宿主', { exact: true }).selectOption('codex');
    assert.equal(await settings.getByText('保留的文件', { exact: true }).count(), 0);
    await settings.getByLabel('宿主', { exact: true }).selectOption('cc');
    await settings.getByLabel('配置目录', { exact: true }).selectOption('custom');
    await settings.getByLabel('绝对路径', { exact: true }).fill(custom.root);
    assert.equal(await preview.count(), 0);
    assert.equal(await receiptFile.count(), 0);
    await settings.getByRole('button', { name: '检查', exact: true }).click();
    await preview.waitFor();
    assert.equal(await settings.getByText('保留的文件', { exact: true }).count(), 0);
    assert.deepEqual(adapterRequests, [
      { host: 'cc', root: claude.root, action: 'connect' },
      { host: 'cc', root: claude.root, action: 'repair' },
      { host: 'cc', root: custom.root, action: 'status' },
    ]);
  });

  const onDemand = {
    enabled: false, available: true, registered: false, running: false, paused: false,
    reason: 'off', message: '登录保活已关闭，可按需启动。',
  };
  const resident = { ...onDemand };
  await run(browser, 'login switch waits for readback and offers refresh after a refused change', {
    desktop: { resident },
  }, async (env) => {
    const { page, loginChanges } = env;
    // Given the local service currently starts on demand
    const setting = page.getByRole('region', { name: 'Start at login', exact: true });
    const control = setting.getByRole('switch', { name: 'Start at login', exact: true });
    const refresh = setting.getByRole('button', { name: 'Refresh status' });
    await control.waitFor({ timeout: 5_000 });
    await page.clock.install();
    assert.equal(await control.getAttribute('aria-checked'), 'false');
    assert.equal(await refresh.count(), 0);

    // When I switch it on and the API only acknowledges the request
    const acknowledge = await submitLoginChange(env, () =>
      control.evaluate((element) => { element.click(); element.click(); }));
    assert.deepEqual(loginChanges, [{ enabled: true }]);
    assert.equal(await control.getAttribute('aria-checked'), 'false');
    assert.ok(await control.isDisabled());
    const firstRead = page.waitForResponse(ORIGIN + DESKTOP_PATH);
    await acknowledge({ json: { data: { accepted: true, message: '已请求切换。' } } });
    const { data } = await (await firstRead).json();
    assert.equal(data.resident.enabled, false);
    assert.equal(await control.getAttribute('aria-checked'), 'false');
    assert.ok(await control.isDisabled());
    assert.equal(await refresh.count(), 0);
    assert.equal(await setting.innerText(), 'Start at login');

    // Then the switch moves only after a new read reports the saved choice
    Object.assign(resident, {
      enabled: true, registered: true, running: true, reason: 'running', message: '登录保活正在运行。',
    });
    await page.clock.runFor(1_000);
    await setting.getByRole('switch', { name: 'Start at login', checked: true }).waitFor({ timeout: 5_000 });
    assert.ok(await control.isEnabled());
    assert.equal(await setting.innerText(), 'Start at login');

    // A rejected change keeps the current choice and gives one diagnosis and a safe refresh.
    const reject = await submitLoginChange(env, () => control.press('Space'));
    await reject({ status: 409, json: { detail: 'Please stop the active session first.' } });
    await setting.getByRole('alert').getByText('Please stop the active session first.').waitFor();
    assert.ok(await control.isDisabled());
    assert.equal(await control.getAttribute('aria-checked'), 'true');
    await refresh.click();
    await setting.getByRole('alert').waitFor({ state: 'hidden' });
    assert.ok(await control.isEnabled());
    assert.deepEqual(loginChanges, [{ enabled: true }, { enabled: false }]);

    // The handoff can cut the POST connection after taking effect.
    const disconnect = await submitLoginChange(env, () => control.click());
    Object.assign(resident, onDemand);
    await disconnect();
    await setting.getByRole('switch', { name: 'Start at login', checked: false }).waitFor();
    assert.ok(await control.isEnabled());
    assert.equal(await setting.innerText(), 'Start at login');
    assert.deepEqual(loginChanges, [{ enabled: true }, { enabled: false }, { enabled: false }]);
  });

  const unchanged = { ...onDemand };
  await run(browser, 'unconfirmed login change reports one warning after bounded readback', {
    desktop: { resident: unchanged },
  }, async (env) => {
    const { page, loginChanges } = env;
    const setting = page.getByRole('region', { name: 'Start at login', exact: true });
    const control = setting.getByRole('switch', { name: 'Start at login', exact: true });
    const refresh = setting.getByRole('button', { name: 'Refresh status' });
    await control.waitFor({ timeout: 5_000 });
    await page.clock.install();
    const acknowledge = await submitLoginChange(env, () => control.click());
    let read = page.waitForResponse(ORIGIN + DESKTOP_PATH);
    await acknowledge({ json: { data: { accepted: true, message: '已请求切换。' } } });
    await (await read).finished();
    for (const delay of [500, 1_000, 2_000, 4_000]) {
      read = page.waitForResponse(ORIGIN + DESKTOP_PATH, { timeout: 5_000 });
      await page.clock.runFor(delay + 200);
      await (await read).finished();
    }
    const alert = setting.getByRole('alert');
    await alert.getByText('Could not confirm the login setting changed.', { exact: true }).waitFor();
    assert.equal(await control.getAttribute('aria-checked'), 'false');
    assert.ok(await control.isDisabled());

    // A later explicit refresh reads the current setting without sending another change.
    Object.assign(unchanged, {
      enabled: true, registered: true, running: true, reason: 'running', message: '登录保活正在运行。',
    });
    await refresh.click();
    await alert.waitFor({ state: 'hidden' });
    assert.equal(await control.getAttribute('aria-checked'), 'true');
    assert.ok(await control.isEnabled());
    assert.deepEqual(loginChanges, [{ enabled: true }]);
  });
} finally {
  await browser?.close();
  await new Promise((done) => sink.close(done));
}
