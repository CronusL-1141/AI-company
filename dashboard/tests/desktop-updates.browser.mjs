// Arguments: isolated Dashboard build, installed Playwright module, headless Chromium executable.
import assert from 'node:assert/strict';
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

async function fixture(browser, { language = 'en', width = 1440, desktop = {} } = {}) {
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
  await context.routeWebSocket('**/*', () => {});
  await context.route('**/*', async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin !== ORIGIN || request.method() !== 'GET') {
      unexpected.push(request.url());
      await route.abort();
      return;
    }
    if (url.pathname === '/api/releases/latest') {
      requests.push(url.pathname + url.search);
      await new Promise((done) => pending.push(async (options) => {
        try {
          await route.fulfill(options);
        } finally {
          done();
        }
      }));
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
  return { context, page, updates, check, requests, unexpected, errors, pending };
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
} finally {
  await browser?.close();
  await new Promise((done) => sink.close(done));
}
