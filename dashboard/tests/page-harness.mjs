// Renders a page's source as written, with its hooks kept between renders, against answers
// the test gives: what each query returns and what each API write answers. Clicks call the
// handlers the page attached, and the next render shows what they changed.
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
const SRC = fileURLToPath(new URL('../src/', import.meta.url));
const h = React.createElement;

/** Plain stand-ins for the UI kit: same props, host elements, dialogs only while open. */
function uiKit() {
  const pass = (tag, extra = {}) => ({ children, render, nativeButton: _native, size: _size, variant: _variant, ...props }) =>
    render ? React.cloneElement(render, { ...props, ...extra }, children) : h(tag, { ...props, ...extra }, children);
  const DialogOpen = React.createContext(false);
  const TabValue = React.createContext(null);
  const kit = {
    '@/components/ui/button': { Button: pass('button'), buttonVariants: () => '' },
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
      Dialog: ({ open, onOpenChange, children }) => (open ? h('div', { 'data-dialog-root': true, onOpenChange }, children) : null),
      // Where the focus starts is a marker holding the same ref as the element it starts on.
      DialogContent: ({ children, showCloseButton: _close, initialFocus, ...props }) => h('div', { role: 'dialog', ...props },
        initialFocus ? h('i', { hidden: true, 'data-initial-focus': true, ref: initialFocus }) : null, children),
      DialogHeader: pass('div'), DialogFooter: pass('div'), DialogTitle: pass('h2'), DialogDescription: pass('p'),
      DialogClose: pass('button'), DialogTrigger: pass('button'),
    },
    '@/components/ui/select': {
      Select: ({ value, onValueChange, children }) => h('div', { 'data-select': value, onValueChange }, children),
      SelectTrigger: pass('div'), SelectValue: ({ children }) => h('span', null, children), SelectContent: pass('div'),
      SelectItem: ({ value, children }) => h('option', { value }, children),
    },
    '@/components/ui/tabs': {
      Tabs: ({ value, onValueChange, children }) => h(TabValue.Provider, { value }, h('div', { 'data-tabs': value, onValueChange }, children)),
      TabsList: pass('div', { role: 'tablist' }),
      TabsTrigger: ({ value, children }) => h('button', { role: 'tab', 'data-value': value }, children),
      TabsContent: ({ value, children }) => h(TabValue.Consumer, null, (current) => (current === value ? h('div', { role: 'tabpanel' }, children) : null)),
    },
    '@/components/ui/tooltip': { Tooltip: pass('span'), TooltipTrigger: pass('span'), TooltipContent: () => null, TooltipProvider: pass('span') },
    '@/components/ui/switch': { Switch: (props) => h('input', { type: 'checkbox', ...props }) },
  };
  kit.DialogOpen = DialogOpen;
  return kit;
}

/**
 * entry: source path under src/ and its export; answer(queryKey, query) -> what useQuery returns
 * (default: no data); api(path, options) -> the body an API call answers (throw to fail it).
 */
export function pageHarness({ entry, exportName, props = {}, answer = () => ({}), api = async () => ({}),
  params = {}, search = '', path = '/', phone = false, mocks: extra = {} }) {
  const cache = new Map();
  const slots = new Map();
  const hookIndexes = new Map();
  let activePath = '';
  const queries = [];
  const calls = [];
  const navigations = [];
  const invalidations = [];
  let searchParams = new URLSearchParams(search);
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
    useEffect: () => {},
    useLayoutEffect: () => {},
    useId: () => `id-${activePath.length}-${hookIndexes.get(activePath) || 0}`,
    useContext: (context) => context._currentValue,
    useSyncExternalStore: (_subscribe, snapshot) => snapshot(),
  };

  function mutation(options) {
    const [state, setState] = slot({ status: 'idle', error: null, data: undefined });
    const run = async (variables, callbacks = {}) => {
      setState({ status: 'pending', error: null, data: undefined });
      try {
        const data = await options.mutationFn(variables);
        setState({ status: 'success', error: null, data });
        await options.onSuccess?.(data, variables);
        callbacks.onSuccess?.(data, variables);
        return data;
      } catch (error) {
        setState({ status: 'error', error, data: undefined });
        options.onError?.(error, variables);
        callbacks.onError?.(error, variables);
        throw error;
      }
    };
    return {
      ...state,
      isPending: state.status === 'pending', isError: state.status === 'error', isSuccess: state.status === 'success',
      mutate: (variables, callbacks) => { pending.push(run(variables, callbacks).catch(() => {})); },
      mutateAsync: run,
      reset: () => setState({ status: 'idle', error: null, data: undefined }),
    };
  }

  const client = {
    invalidateQueries: async (query) => { invalidations.push(query); },
    refetchQueries: async () => {},
    setQueryData: () => {},
    getQueryData: () => undefined,
    cancelQueries: async () => {},
  };
  const mocks = {
    react: ReactHooks,
    'lucide-react': new Proxy({}, { get: (_, name) => (name === '__esModule' ? false : () => null) }),
    'react-router-dom': {
      Link: ({ children, to, ...rest }) => h('a', { href: typeof to === 'string' ? to : String(to), ...rest }, children),
      useParams: () => params,
      useSearchParams: () => [searchParams, (next) => {
        searchParams = new URLSearchParams(typeof next === 'function' ? next(searchParams) : next);
        navigations.push(`?${searchParams}`);
      }],
      useNavigate: () => (to) => navigations.push(to),
      useLocation: () => ({ pathname: path, search: `?${searchParams}` }),
      useMatch: () => null,
    },
    '@tanstack/react-query': {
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
    '@/i18n': { useT: () => translations, useLang: () => 'zh' },
    '@/api/client': {
      apiFetch: async (apiPath, options) => {
        calls.push({ path: apiPath, method: options?.method ?? 'GET', body: options?.body ? JSON.parse(options.body) : undefined });
        return api(apiPath, options);
      },
      ApiHttpError: class ApiHttpError extends Error {},
    },
    '@/hooks/useMedia': { useMedia: () => phone, PHONE: '(max-width: 620px)' },
    '@/components/desk/clock': { useMinuteClock: () => Date.now() },
    ...uiKit(),
    ...extra,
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

  translations = load('i18n/zh.ts').zh;
  const Page = load(entry)[exportName];
  assert.ok(Page, `${entry} exports ${exportName}`);
  const render = () => expand(h(Page, props));
  return {
    load, render, queries, calls, navigations, invalidations, t: translations,
    html: () => renderToStaticMarkup(render()),
    search: () => searchParams,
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

/** The one button (or link, or element with an onClick) whose text or label is `name`. */
export function control(tree, name, { exact = true } = {}) {
  const hits = all(tree, (node) => (node.props.onClick || node.type === 'a' || node.props.type === 'submit')
    && [textOf(node).trim(), node.props['aria-label'], node.props.title]
      .some((label) => typeof label === 'string' && (exact ? label === name : label.includes(name))));
  assert.equal(hits.length, 1, `one control named ${name}, found ${hits.length}`);
  return hits[0];
}

export const event = (value) => ({ preventDefault() {}, stopPropagation() {}, target: { value, checked: value } });
