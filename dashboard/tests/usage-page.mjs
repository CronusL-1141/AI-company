// The usage pages over the real query client and a service with usage to report: what a visitor
// presses is pressed here, and what the page then asks for and shows is read back.
// Not a test file itself (npm test runs tests/*.test.mjs).
import { createRequire } from 'node:module';
import { renderToStaticMarkup } from 'react-dom/server';
import { all, control, pageHarness } from './page-harness.mjs';

const { QueryClient, QueryObserver, focusManager, onlineManager } = createRequire(import.meta.url)('@tanstack/react-query');

export const CC = 'claude-code';
export const ALPHA = 'codex:alpha';
export const BETA = `${CC}:beta`;
export const MODELS = [
  { key: ALPHA, label: 'alpha', harness: 'codex', color: 1, members: [] },
  { key: BETA, label: 'beta', harness: CC, color: 2, members: [] },
];
// Four projects, two of them without a colour as beyond the seven, and usage without a project.
export const OWNERS = [
  { key: 'p-ink', label: 'Ink', harness: null, color: 1, members: [] },
  { key: 'p-elm', label: 'Elm', harness: null, color: 2, members: [] },
  { key: 'p-gone-1234', label: null, harness: null, color: null, members: [] },
  { key: 'p-oak', label: 'Oak', harness: null, color: null, members: [] },
  { key: 'unassigned', label: null, harness: null, color: null, members: [] },
];
/** Dollars a message of each host costs. */
const PRICE = { [CC]: 2, codex: 5, 'new-host': 1 };

export const value = (output, extra = {}) => ({ output_tokens: output, input_tokens: output * 100,
  cache_creation_tokens: 0, cache_read_tokens: output * 1000, requests: 3, ...extra });

/**
 * The amounts beside a series: the steps and groups are its own. `costs(start, key)` is what a
 * group's requests in a step come to, and how many of them have no amount.
 */
export function amountsOf(series, costs = () => ['1.000000000000'], changes = {}) {
  const left = new Map();
  const buckets = series.buckets.map(({ start, values }) => {
    const unpriced = {};
    const amounts = Object.fromEntries(Object.entries(values).map(([key, { requests }]) => {
      const [amount, missing = amount === null ? requests : 0] = costs(start, key);
      if (missing > 0) {
        unpriced[key] = missing;
        left.set(key, (left.get(key) ?? 0) + missing);
      }
      return [key, { amount_usd: amount, priced_requests: requests - missing, unpriced_requests: missing, assumed_tier_requests: 0 }];
    }));
    return { start, values: amounts, unpriced };
  });
  return {
    basis: 'api_equivalent', currency: 'USD', buckets,
    unpriced: [...left].sort(([, a], [, b]) => b - a).map(([key, requests]) => (
      { key, harness: key.split(':')[0], model: key.split(':')[1] || null, requests })),
    unpriced_hosts: [], pending_requests: 0, catalog_version: 'list-2', first_catalogs: [],
    ...changes,
  };
}

// ---------------------------------------------------------------- the service

export const TODAY = '2026-12-16';
/** The hour the service's clock is in. */
export const NOW_HOUR = 5;
const DAY = 86_400_000;
const two = (number) => String(number).padStart(2, '0');
export const shifted = (day, by) => new Date(Date.parse(`${day}T00:00:00Z`) + by * DAY).toISOString().slice(0, 10);

/** The hours of a day at the service, eight hours behind UTC; on 1 November 2026 one hour comes twice. */
function hoursOf(day) {
  const hours = Array.from({ length: 24 }, (_, hour) => `${day}T${two(hour)}:00:00-08:00`);
  if (day !== '2026-11-01') return hours;
  return [`${day}T00:00:00-07:00`, `${day}T01:00:00-07:00`, ...hours.slice(1)];
}
const upToNow = (hours) => hours.filter((start) => start <= `${TODAY}T${two(NOW_HOUR)}:00:00-08:00`);

/** The steps a request asks for, refused where the real routes refuse it (src/aiteam/api/series_query.py). */
function stepsOf({ grain = 'day', span, first_day: first, last_day: last }) {
  const refuse = (reason) => { throw new Error(`400 ${reason}`); };
  if (first === undefined && last === undefined) {
    const count = Number(span ?? 365);
    if (!{ day: [7, 30, 90, 365], hour: [24, 48, 72] }[grain].includes(count)) refuse(`span ${span}`);
    return grain === 'day' ? Array.from({ length: count }, (_, index) => shifted(TODAY, index - count + 1))
      : upToNow([-3, -2, -1, 0].flatMap((by) => hoursOf(shifted(TODAY, by)))).slice(-count);
  }
  if (span !== undefined) refuse('span with first_day and last_day');
  if (!first || !last) refuse('first_day and last_day come in a pair');
  if (first > last || first < '2020-01-01' || last > TODAY) refuse(`${first} to ${last}`);
  const days = [];
  for (let day = first; day <= last; day = shifted(day, 1)) days.push(day);
  if (grain === 'day') return days;
  if (days.length > 3) refuse('at most 3 days by the hour');
  return upToNow(days.flatMap(hoursOf));
}

/**
 * What the usage routes answer. `uses` are [day, hour, host, project, messages], a message one output
 * token; `today` is the usage of 02:00 today by host and project, open to change while a page is open.
 */
function answerOf({ today, uses, recordedFrom, unmetered }, path) {
  const url = new URL(path, 'http://os');
  if (url.pathname === '/api/usage/imports') return { data: [], total: 0 };
  const ask = Object.fromEntries(url.searchParams);
  const ledger = [...uses, ...Object.entries(today).flatMap(([host, projects]) => (
    Object.entries(projects).map(([project, messages]) => [TODAY, 2, host, project, messages])))];
  const groupOf = { model: (host) => (host === CC ? BETA : ALPHA), project: (_, project) => project, none: () => 'all' }[ask.group_by];
  const dollars = new Map();
  const present = new Set();
  const step = (start) => {
    const [day, hour] = [start.slice(0, 10), start.length > 10 ? Number(start.slice(11, 13)) : null];
    const [messages, amounts] = [{}, {}];
    for (const [usedDay, usedHour, host, project, count] of ledger) {
      if (usedDay !== day || (hour !== null && hour !== usedHour)) continue;
      if ((ask.harness && ask.harness !== host) || (ask.project_id && ask.project_id !== project)) continue;
      const key = groupOf(host, project);
      messages[key] = (messages[key] ?? 0) + count;
      amounts[key] = (amounts[key] ?? 0) + count * PRICE[host];
      present.add(key);
    }
    dollars.set(start, amounts);
    const missed = hour === null && unmetered.includes(day);
    let state = missed ? 'unmeasured' : 'measured';
    if (recordedFrom === null || day < recordedFrom) state = 'no_record';
    return {
      start, state, complete: state === 'measured', active: missed || Object.keys(messages).length > 0,
      unmeasured: missed ? { [CC]: 1 } : {},
      values: Object.fromEntries(Object.entries(messages).map(([key, count]) => [key, value(count, { requests: count })])),
    };
  };
  const buckets = stepsOf(ask).map(step);
  const days = ledger.map(([day, hour]) => `${day}T${two(hour)}:00:00-08:00`).sort();
  const usage = {
    metric: 'usage_sum', grain: ask.grain, span: buckets.length, group_by: ask.group_by, utc_offset_minutes: -480,
    groups: [...MODELS, ...OWNERS].filter(({ key }) => present.has(key)), buckets,
    coverage: Object.fromEntries([...Object.keys(today), ...uses.map(([, , host]) => host)].map((host) => [host, {}])),
    recorded_from: recordedFrom, last_used_at: days.at(-1) ?? null, generated_at: `${TODAY}T13:10:00Z`,
  };
  return { data: url.pathname === '/api/usage/series' ? usage : amountsOf(usage, (start, key) => [String(dollars.get(start)[key])]) };
}

// ---------------------------------------------------------------- the page

/** What react-query's hooks do, on the real client: a component keeps its observer from render to render. */
const queryHooks = (client, hooks) => ({
  useQueryClient: () => client,
  keepPreviousData: (previous) => previous,
  useQuery: (options) => {
    const [{ observer, seen }] = hooks.useState(() => ({ observer: new QueryObserver(client, options), seen: { stop: null } }));
    observer.setOptions(options);
    hooks.useEffect(() => { seen.stop ??= observer.subscribe(() => {}); }, []);
    return observer.getOptimisticResult(client.defaultQueryOptions(options));
  },
  useMutation: () => ({ mutate() {}, mutateAsync: async () => undefined, reset() {}, isPending: false, error: null }),
  useInfiniteQuery: () => ({ data: undefined, isLoading: false, hasNextPage: false, fetchNextPage: async () => {} }),
});

/** The keys of the window while a page is open: its listeners come and go with the page's effects. */
function keyWindow() {
  const listeners = new Set();
  return {
    addEventListener: (type, listener) => { if (type === 'keydown') listeners.add(listener); },
    removeEventListener: (_type, listener) => listeners.delete(listener),
    press: (key) => {
      const body = {};
      globalThis.document = { body };
      try {
        for (const listener of [...listeners]) listener({ key, target: body, defaultPrevented: false });
      } finally { delete globalThis.document; }
    },
  };
}

/** Both hosts at 02:00 today, in two projects. */
const bothHosts = () => ({ [CC]: { 'p-ink': 40, 'p-elm': 2 }, codex: { 'p-ink': 300 } });

/** A usage page, the overview unless another is named, opened at an address. */
export async function openUsage({
  lang = 'zh', today = bothHosts(), uses = [], recordedFrom = TODAY, unmetered = [], address = '',
  entry = 'pages/UsageOverviewPage.tsx', exportName = 'UsageOverviewPage', params = {}, others = {},
} = {}) {
  /** `failing`: how many of the next usage reads fail (they are not tried again); `held`: what lets go the reads that wait. */
  const service = { today, uses, recordedFrom, unmetered, failing: 0, held: null };
  const requests = [];
  const tips = [];
  let pass = 0;
  let effects = [];
  let keys = keyWindow();
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: 30_000, retry: false } } });
  client.mount();

  const make = (search) => pageHarness({
    entry, exportName, lang, search, params,
    api: async (path) => {
      const other = Object.keys(others).find((known) => path.split('?')[0] === known);
      if (other) return others[other];
      if (!/^\/api\/(usage|pricing\/usage-series)/.test(path)) return { data: [], success: true };
      requests.push({ pass, path });
      if (service.failing > 0 && path.startsWith('/api/usage/series')) { service.failing -= 1; throw new Error('service down'); }
      const answer = answerOf(service, path);
      if (service.held) await new Promise((go) => { service.held.push(go); });
      return answer;
    },
    mocks: (hooks) => ({
      react: { ...hooks, useEffect: (run, deps) => {
        const [kept] = hooks.useState(() => ({ deps: null, stop: null }));
        effects.push(() => {
          if (kept.deps && deps && deps.every((dep, index) => Object.is(dep, kept.deps[index]))) return;
          kept.stop?.();
          kept.stop = run() ?? null;
          kept.deps = deps ?? null;
        });
      } },
      '@tanstack/react-query': queryHooks(client, { ...hooks, useEffect: (run) => { effects.push(run); } }),
      '@/api/sync': { useSyncNodes: () => ({ data: undefined }) },
      // The real tip, and beside it everything there is to point at.
      '@/components/usage-overview/ChartTip': { useChartTip: () => {
        const real = h.load('components/usage-overview/ChartTip.tsx').useChartTip();
        return { ...real, bind: (content) => { tips.push(content); return real.bind(content); } };
      } },
      '@/components/usage-overview/UsageTransferControls': { UsageTransferControls: () => null },
      '@/components/usage-overview/ImportedComputers': { ImportedComputers: () => null },
    }),
  });

  let h = make(address);
  let [tree, html] = [null, ''];
  const quiet = async () => { do await new Promise((done) => { setTimeout(done); }); while (!service.held && client.isFetching() > 0); };
  const settle = async () => {
    await quiet();
    for (let last = null; last !== html + h.search() + requests.length;) {
      last = html + h.search() + requests.length;
      pass += 1;
      tips.length = 0;
      effects = [];
      tree = h.render();
      html = renderToStaticMarkup(tree);
      globalThis.window = keys;
      try { for (const run of effects) run(); } finally { delete globalThis.window; }
      await quiet();
    }
  };
  await settle();

  const t = h.t;
  const act = async (run) => { await run(); await settle(); };
  return {
    t, text: t.usageOverview, service, requests, tips, act,
    get html() { return html; },
    get tree() { return tree; },
    get history() { return h.history; },
    /** What the page asked for since the last look, by the question alone. */
    asked: () => requests.splice(0).map(({ path }) => path),
    settle,
    /** Presses a button by its name, or the one with this name in a group of them. */
    press: (name, choice) => act(() => {
      const within = choice === undefined ? tree : all(tree, (node) => node.props.role === 'group' && node.props['aria-label'] === name)[0];
      control(within, choice ?? name).props.onClick({ currentTarget: null });
    }),
    key: (name) => act(() => keys.press(name)),
    go: (change) => act(() => change(h.history)),
    /** From here on what the page asks for stays under way, until `answer`. */
    hold: () => { service.held = []; },
    answer: () => act(() => {
      const waiting = service.held;
      service.held = null;
      for (const go of waiting) go();
    }),
    /** Leaves the page, and opens it again at the same address: a new page, the client's answers kept. */
    async reopen() {
      for (const query of client.getQueryCache().getAll()) for (const observer of [...query.observers]) observer.destroy();
      keys = keyWindow();
      h = make(String(h.search()));
      html = '';
      await settle();
    },
    /** The window loses and regains the focus, the machine its network. */
    comeBack: () => act(() => {
      for (const on of [false, true]) { focusManager.setFocused(on); onlineManager.setOnline(on); }
    }),
  };
}
