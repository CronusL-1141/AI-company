// The usage pages over the real query client and a service with usage to report (usage-service.mjs): what
// a visitor presses is pressed here, and what the page then asks for and shows is read back.
// Not a test file itself (npm test runs tests/*.test.mjs).
import { createRequire } from 'node:module';
import { renderToStaticMarkup } from 'react-dom/server';
import { all, ApiHttpError, control, pageHarness } from './page-harness.mjs';
import { answerOf, CC, TODAY } from './usage-service.mjs';

const { QueryClient, QueryObserver, focusManager, onlineManager } = createRequire(import.meta.url)('@tanstack/react-query');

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

/** A usage page, the overview unless another is named, opened at an address. What there is to report: see `answerOf`. */
export async function openUsage({
  lang = 'zh', today = bothHosts(), uses = [], recordedFrom = TODAY, unmetered = [], now = `${TODAY}T05:00:00-08:00`, address = '',
  entry = 'pages/UsageOverviewPage.tsx', exportName = 'UsageOverviewPage', params = {}, others = {},
} = {}) {
  /** `failing`: how many of the next usage reads fail (they are not tried again); `held`: what lets go the reads that wait. */
  const service = { today: structuredClone(today), uses, recordedFrom, unmetered, now, failing: 0, held: null };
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
      if (!/^\/api\/(usage|pricing\/usage-)/.test(path)) return { data: [], success: true };
      requests.push({ pass, path });
      if (path === '/api/usage/imports?offset=0') return { data: [], total: 0 };
      if (service.failing > 0 && path.startsWith('/api/usage/overview')) { service.failing -= 1; throw new Error('service down'); }
      const answer = answerOf(service, path, (reason) => { throw new ApiHttpError(400, reason); });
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
    /** What the tooltips of the page say, as given to them. */
    get hints() { return h.hints; },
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
