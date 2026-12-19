// The real useRealtimeEvents hook on a real QueryClient, with the messages sent by hand and
// the clock moved by the test.
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import ts from 'typescript';
import { focusManager, QueryClient } from '@tanstack/react-query';

const require = createRequire(import.meta.url);

export function harness(t) {
  t.mock.timers.enable({ apis: ['setTimeout', 'Date'] });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const events = [];
  const invalidations = [];
  const effects = [];
  let options;
  const original = client.invalidateQueries.bind(client);
  client.invalidateQueries = (filters, options) => {
    invalidations.push(filters.queryKey.join('/'));
    return original(filters, options);
  };
  const mocks = {
    react: {
      useCallback: (callback) => callback,
      useRef: (current) => ({ current }),
      useMemo: (factory) => factory(),
      useEffect: (effect) => effects.push(effect),
    },
    'react-use-websocket': { default: (_, value) => { options = value; return { sendJsonMessage() {} }; } },
    '@tanstack/react-query': { useQueryClient: () => client, focusManager },
    '../api/client': { WS_URL: 'ws://test.invalid' },
    '../stores/websocket': { useWSStore: (select) => select({ addEvent: (event) => events.push(event), setConnected() {} }) },
  };
  function load(path) {
    const source = readFileSync(path, 'utf8');
    const code = ts.transpileModule(source, {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
    }).outputText;
    const module = { exports: {} };
    new Function('require', 'module', 'exports', code)((name) => {
      if (name in mocks) return mocks[name];
      if (name.startsWith('.')) return load(new URL(`${name}.ts`, path));
      return require(name);
    }, module, module.exports);
    return module.exports;
  }
  load(new URL('../src/hooks/useRealtimeEvents.ts', import.meta.url)).useRealtimeEvents();
  const rules = load(new URL('../src/api/refreshRules.ts', import.meta.url));
  let cleanups = effects.map((effect) => effect());
  const unmount = () => cleanups.forEach((cleanup) => cleanup?.());
  t.after(() => { unmount(); client.clear(); focusManager.setFocused(undefined); });
  return {
    client, events, invalidations,
    /** src/api/refreshRules.ts, as the hook reads it. */
    rules,
    emit(type, data = {}) { options.onMessage({ data: JSON.stringify({ type: 'event', event_type: type, data }) }); },
    /** The service wrote rows of these tables. */
    changed(...tables) { options.onMessage({ data: JSON.stringify({ type: 'changed', channel: 'tables', tables }) }); },
    /** What one tool call sends: its event, and the tables its rows went to. */
    toolCall(data = {}) { this.emit('cc.tool_use', data); this.changed('agent_activities', 'agents', 'events'); },
    open() { options.onOpen(); },
    close() { options.onClose(); },
    raw(data) { options.onMessage({ data }); },
    unmount,
    remountEffects() { unmount(); cleanups = effects.map((effect) => effect()); },
  };
}
