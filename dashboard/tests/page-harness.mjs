// Renders a page's source as written, with its hooks kept between renders, against answers
// the test gives: what each query returns and what each API write answers. Clicks call the
// handlers the page attached, and the next render shows what they changed. Effects run only
// when a test asks (runEffects), after the render that set them up.
// Not a test file itself (npm test runs tests/*.test.mjs).
import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const require = createRequire(import.meta.url);
export const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');
const ts = require('typescript');
const { createStore } = require('zustand/vanilla');
const SRC = fileURLToPath(new URL('../src/', import.meta.url));
const h = React.createElement;

/** zustand's `create`, reading the store's current state: its own binding needs React's renderer. */
function bindStore(init) {
  const api = createStore(init);
  return Object.assign((select = (state) => state) => select(api.getState()), api);
}

/**
 * Plain stand-ins for the UI kit: same props, host elements, dialog content only while open. A
 * part's `variant` stays on its element, so a test can tell a destructive confirm from a cancel. What
 * a tooltip would say goes to `hints` instead of the page.
 */
function uiKit(hints) {
  // A `render` element keeps its own children unless the part is given some.
  const pass = (tag, extra = {}) => ({ children, render, nativeButton: _native, size: _size, ...props }) =>
    render ? React.cloneElement(render, { ...props, ...extra }, ...(children === undefined ? [] : [children]))
      : h(tag, { ...props, ...extra }, children);
  const button = pass('button');
  const DialogState = React.createContext({ open: false });
  /** A trigger or close: a button that asks its dialog to open or close. */
  const toggle = (next) => (props) => h(DialogState.Consumer, null, ({ onOpenChange }) => h(button, {
    ...props, onClick: (clicked) => { props.onClick?.(clicked); onOpenChange?.(next); } }));
  const TabValue = React.createContext(null);
  return {
    '@/components/ui/button': { Button: button, buttonVariants: () => '' },
    '@/components/ui/badge': { Badge: pass('span') },
    '@/components/ui/card': { Card: pass('section'), CardHeader: pass('div'), CardTitle: pass('h3'), CardContent: pass('div'), CardDescription: pass('p'), CardFooter: pass('div') },
    '@/components/ui/input': { Input: (props) => h('input', props) },
    '@/components/ui/textarea': { Textarea: (props) => h('textarea', props) },
    '@/components/ui/label': { Label: pass('label') },
    '@/components/ui/skeleton': { Skeleton: () => h('i', { 'data-skeleton': true }) },
    '@/components/ui/separator': { Separator: () => h('hr') },
    '@/components/ui/alert': { Alert: pass('div', { role: 'alert' }), AlertTitle: pass('strong'), AlertDescription: pass('div') },
    '@/components/ui/progress': { Progress: () => h('progress') },
    '@/components/ui/table': { Table: pass('table'), TableHeader: pass('thead'), TableBody: pass('tbody'), TableRow: pass('tr'), TableHead: pass('th'), TableCell: pass('td') },
    '@/components/ui/dialog': {
      Dialog: ({ open, onOpenChange, children }) => h(DialogState.Provider, { value: { open: !!open, onOpenChange } }, children),
      // Where the focus starts is a marker holding the same ref as the element it starts on.
      DialogContent: ({ children, showCloseButton: _close, initialFocus, ...props }) => h(DialogState.Consumer, null, ({ open }) =>
        (open ? h('div', { role: 'dialog', ...props },
          initialFocus ? h('i', { hidden: true, 'data-initial-focus': true, ref: initialFocus }) : null, children) : null)),
      DialogHeader: pass('div'), DialogFooter: pass('div'), DialogTitle: pass('h2'), DialogDescription: pass('p'),
      DialogClose: toggle(false), DialogTrigger: toggle(true),
    },
    '@/components/ui/popover': {
      Popover: ({ open, onOpenChange, children }) => h(DialogState.Provider, { value: { open: !!open, onOpenChange } }, children),
      PopoverTrigger: toggle(true),
      PopoverContent: ({ children }) => h(DialogState.Consumer, null, ({ open }) => (open ? h('div', { role: 'dialog' }, children) : null)),
    },
    '@/components/ui/select': {
      Select: ({ value, onValueChange, onOpenChange, children }) => h('div', { 'data-select': value, onValueChange, onOpenChange }, children),
      SelectTrigger: pass('div'), SelectValue: ({ children }) => h('span', null, children), SelectContent: pass('div'),
      SelectItem: ({ value, children }) => h('option', { value }, children),
    },
    '@/components/ui/tabs': {
      Tabs: ({ value, onValueChange, children }) => h(TabValue.Provider, { value }, h('div', { 'data-tabs': value, onValueChange }, children)),
      TabsList: pass('div', { role: 'tablist' }),
      TabsTrigger: ({ value, children }) => h('button', { role: 'tab', 'data-value': value }, children),
      TabsContent: ({ value, children }) => h(TabValue.Consumer, null, (current) => (current === value ? h('div', { role: 'tabpanel' }, children) : null)),
    },
    '@/components/ui/tooltip': { Tooltip: pass('span'), TooltipTrigger: pass('span'), TooltipContent: ({ children }) => { hints.push(children); return null; }, TooltipProvider: pass('span') },
    '@/components/ui/switch': { Switch: (props) => h('input', { type: 'checkbox', ...props }) },
  };
}

/** As the page's client throws it (src/api/client.ts): what the service answered instead of what was asked. */
export class ApiHttpError extends Error {
  constructor(status, detail) {
    super(typeof detail === 'string' ? detail : detail?.message ?? 'API request failed');
    this.name = 'ApiHttpError';
    Object.assign(this, { status, detail });
  }
}

/**
 * entry: source path under src/ and its export (optional when a test only loads modules or renders
 * other exports); answer(queryKey, query) -> what useQuery returns (default: no data);
 * api(path, options) -> the body an API call answers (throw to fail it); outlet: what a route
 * outlet shows; client: the query client's getQueryData and setQueryData, and what an
 * invalidation does besides being recorded; mocks: modules to stand in for a page's own, or what
 * makes them out of the hooks a component calls (for a stand-in that is itself a hook).
 */
export function pageHarness({ entry, exportName, props = {}, answer = () => ({}), api = async () => ({}),
  params = {}, search = '', path = '/', phone = false, lang = 'zh', outlet = null, client: clientAnswers = {},
  mocks: extra = {} }) {
  const cache = new Map();
  const slots = new Map();
  const hookIndexes = new Map();
  let activePath = '';
  const queries = [];
  const calls = [];
  const navigations = [];
  const mutations = [];
  const invalidations = [];
  const languageChoices = [];
  const hints = [];
  let effects = [];
  // The address, its earlier steps before it: an update is a step of its own unless it says `replace`.
  const history = [new URLSearchParams(search)];
  let translations;
  let pending = [];

  function slot(initial) {
    const at = activePath;
    const index = hookIndexes.get(at) || 0;
    hookIndexes.set(at, index + 1);
    const values = slots.get(at) || [];
    if (!(index in values)) values[index] = typeof initial === 'function' ? initial() : initial;
    slots.set(at, values);
    return [values[index], (next) => { values[index] = typeof next === 'function' ? next(values[index]) : next; }];
  }
  const ReactHooks = {
    ...React,
    useState: slot,
    useRef: (initial) => slot(() => ({ current: initial }))[0],
    useReducer: (reducer, initial, init) => {
      const [value, set] = slot(() => (init ? init(initial) : initial));
      return [value, (action) => set((previous) => reducer(previous, action))];
    },
    useMemo: (make) => make(),
    useCallback: (fn) => fn,
    useEffect: (effect) => { effects.push(effect); },
    useLayoutEffect: () => {},
    useId: () => `id-${activePath.length}-${hookIndexes.get(activePath) || 0}`,
    useContext: (context) => context._currentValue,
    useSyncExternalStore: (_subscribe, snapshot) => snapshot(),
  };

  /** As TanStack's: pending until the hook's own onSuccess or onError has finished; it keeps the last call's variables. */
  function mutation(options) {
    mutations.push(options);
    const [state, setState] = slot({ status: 'idle', error: null, data: undefined, variables: undefined });
    const run = async (variables, callbacks = {}) => {
      setState({ status: 'pending', error: null, data: undefined, variables });
      try {
        const data = await options.mutationFn(variables);
        await options.onSuccess?.(data, variables);
        setState({ status: 'success', error: null, data, variables });
        callbacks.onSuccess?.(data, variables);
        return data;
      } catch (error) {
        await options.onError?.(error, variables);
        setState({ status: 'error', error, data: undefined, variables });
        callbacks.onError?.(error, variables);
        throw error;
      }
    };
    return {
      ...state,
      isPending: state.status === 'pending', isError: state.status === 'error', isSuccess: state.status === 'success',
      mutate: (variables, callbacks) => { pending.push(run(variables, callbacks).catch(() => {})); },
      mutateAsync: run,
      reset: () => setState({ status: 'idle', error: null, data: undefined, variables: undefined }),
    };
  }

  const client = {
    refetchQueries: async () => {},
    setQueryData: () => {},
    getQueryData: () => undefined,
    cancelQueries: async () => {},
    ...clientAnswers,
    invalidateQueries: async (query) => { invalidations.push(query); await clientAnswers.invalidateQueries?.(query); },
  };
  const mocks = {
    react: ReactHooks,
    'lucide-react': new Proxy({}, { get: (_, name) => (name === '__esModule' ? false : () => null) }),
    'react-router-dom': {
      Link: ({ children, to, ...rest }) => h('a', { href: typeof to === 'string' ? to : String(to), ...rest }, children),
      // As the router's: active on its own path and below it, marked as the current page.
      NavLink: ({ children, to, className, ...rest }) => {
        const isActive = path === to || path.startsWith(`${to}/`);
        return h('a', { href: to, 'aria-current': isActive ? 'page' : undefined, ...rest,
          className: typeof className === 'function' ? className({ isActive }) : className },
        typeof children === 'function' ? children({ isActive }) : children);
      },
      useParams: () => params,
      useSearchParams: () => [history.at(-1), (next, { replace = false } = {}) => {
        const address = new URLSearchParams(typeof next === 'function' ? next(history.at(-1)) : next);
        if (replace) history.pop();
        history.push(address);
        navigations.push(`?${address}`);
      }],
      useNavigate: () => (to) => navigations.push(to),
      useLocation: () => ({ pathname: path, search: `?${history.at(-1)}` }),
      useMatch: () => null,
      Outlet: () => outlet,
    },
    zustand: { create: (init) => (init ? bindStore(init) : bindStore) },
    '@tanstack/react-query': {
      keepPreviousData: (previous) => previous,
      useQuery: (query) => {
        queries.push(query);
        const enabled = query.enabled !== false;
        const answered = enabled ? answer(query.queryKey, query) : {};
        const data = answered.data !== undefined && query.select ? query.select(answered.data) : answered.data;
        return { isLoading: false, isPending: data === undefined, isError: !!answered.error, error: null,
          fetchStatus: 'idle', dataUpdatedAt: Date.now(), refetch: async () => {}, ...answered, data };
      },
      useInfiniteQuery: (query) => {
        queries.push(query);
        const answered = query.enabled === false ? {} : answer(query.queryKey, query);
        return { isLoading: false, hasNextPage: false, fetchNextPage: async () => {}, ...answered };
      },
      useMutation: mutation,
      useQueryClient: () => client,
    },
    // The language as the provider gives it; a choice is recorded, as the provider would save it.
    '@/i18n': { useT: () => translations, useLang: () => lang, LanguageContext: React.createContext({
      lang, mode: lang, switchLang: (mode) => languageChoices.push(mode), isLoading: false, isSaving: false, error: null }) },
    '@/api/client': {
      apiFetch: async (apiPath, options) => {
        calls.push({ path: apiPath, method: options?.method ?? 'GET', body: options?.body ? JSON.parse(options.body) : undefined });
        return api(apiPath, options);
      },
      ApiHttpError,
      ApiConnectionError: class ApiConnectionError extends Error {},
      ApiRefusedError: class ApiRefusedError extends Error {},
      API_BASE: '',
    },
    '@/hooks/useMedia': { useMedia: () => phone, PHONE: '(max-width: 620px)' },
    '@/components/desk/clock': { useMinuteClock: () => Date.now() },
    ...uiKit(hints),
    ...(typeof extra === 'function' ? extra(ReactHooks) : extra),
  };

  function load(sourcePath) {
    const absolute = ['', '.ts', '.tsx', '/index.ts'].map((suffix) => resolve(SRC, sourcePath) + suffix).find(existsSync);
    assert.ok(absolute, `Missing source: ${sourcePath}`);
    if (cache.has(absolute)) return cache.get(absolute).exports;
    const output = ts.transpileModule(readFileSync(absolute, 'utf8'), { compilerOptions: {
      module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX,
    } }).outputText;
    const module = { exports: {} };
    cache.set(absolute, module);
    new Function('require', 'module', 'exports', 'import_meta_env', output.replaceAll('import.meta.env', '({})'))((name) => {
      if (name.endsWith('.css')) return {};
      if (name in mocks) return mocks[name];
      if (name.startsWith('@/')) return load(name.slice(2));
      if (name.startsWith('.')) {
        const target = resolve(dirname(absolute), name).slice(SRC.length);
        return mocks[`@/${target}`] ?? load(target);
      }
      return require(name);
    }, module, module.exports);
    return module.exports;
  }

  function expand(element, at = 'root') {
    if (element == null || typeof element !== 'object') return element;
    if (Array.isArray(element)) return element.map((child, index) => expand(child, `${at}/${child?.key ?? index}`));
    if (element.type === React.Fragment) return expand(React.Children.toArray(element.props.children), at);
    const kind = element.type?.$$typeof;
    if (kind === Symbol.for('react.context') || kind === Symbol.for('react.provider')) {
      const context = element.type._context ?? element.type;
      const previous = context._currentValue;
      context._currentValue = element.props.value;
      try { return expand(React.Children.toArray(element.props.children), `${at}/p`); } finally { context._currentValue = previous; }
    }
    if (kind === Symbol.for('react.consumer')) {
      return expand(element.props.children(element.type._context._currentValue), `${at}/c`);
    }
    if (typeof element.type === 'function') {
      activePath = at;
      hookIndexes.set(at, 0);
      return expand(element.type(element.props), `${at}/body`);
    }
    const children = React.Children.toArray(element.props.children);
    const own = { ...element.props, key: element.key };
    delete own.children;
    return h(element.type, own, ...children.map((child, index) => expand(child, `${at}/${child?.key ?? index}`)));
  }

  translations = load(`i18n/${lang}.ts`)[lang];
  /** The page given at construction, or another export (hook state is kept by tree position). */
  function element(source = entry, name = exportName) {
    const Component = load(source)[name];
    assert.ok(Component, `${source} exports ${name}`);
    return h(Component, props);
  }
  if (entry) element(); // a missing page fails at construction, before any test step
  const render = (source, name) => {
    hints.length = 0;
    return expand(element(source, name));
  };
  return {
    load, render, hints, queries, calls, navigations, mutations, invalidations, languageChoices, t: translations,
    html: (source, name) => renderToStaticMarkup(render(source, name)),
    /** Runs the effects the renders since the last call set up, as React does after a commit. */
    runEffects: () => {
      const due = effects;
      effects = [];
      due.forEach((effect) => effect());
    },
    search: () => history.at(-1),
    history,
    /** Lets every write started by a click finish. */
    settle: async () => {
      while (pending.length) {
        const now = pending; pending = [];
        await Promise.all(now);
      }
      await new Promise((done) => setImmediate(done));
    },
  };
}

/** Every element of a rendered tree that `matches`. */
export function all(tree, matches) {
  const found = [];
  (function visit(node) {
    if (node == null || typeof node !== 'object') return;
    if (Array.isArray(node)) { node.forEach(visit); return; }
    if (matches(node)) found.push(node);
    React.Children.forEach(node.props.children, visit);
  })(tree);
  return found;
}

/** The text an element shows. */
export function textOf(node) {
  if (node == null || typeof node === 'boolean') return '';
  if (typeof node !== 'object') return String(node);
  if (Array.isArray(node)) return node.map(textOf).join('');
  return React.Children.toArray(node.props.children).map(textOf).join('');
}

/** Every level a rendered tree shows (LevelTag: a priority, an urgency): its words, and how many of its bars there are and are lit. */
export function levelTags(tree) {
  const classes = (node) => String(node.props.className ?? '').split(' ');
  return all(tree, (node) => classes(node).includes('d-level')).map((node) => {
    const bars = all(node, (part) => part.type === 'rect');
    return { text: textOf(node), critical: classes(node).includes('critical'),
      bars: bars.length, lit: bars.filter((bar) => bar.props.className === 'on').length };
  });
}

/** The one button (or link, or element with an onClick) whose text or label is `name`. */
export function control(tree, name, { exact = true } = {}) {
  const hits = all(tree, (node) => (node.props.onClick || node.type === 'a' || node.props.type === 'submit')
    && [textOf(node).trim(), node.props['aria-label'], node.props.title]
      .some((label) => typeof label === 'string' && (exact ? label === name : label.includes(name))));
  assert.equal(hits.length, 1, `one control named ${name}, found ${hits.length}`);
  return hits[0];
}

export const event = (value) => ({ preventDefault() {}, stopPropagation() {}, target: { value, checked: value } });
