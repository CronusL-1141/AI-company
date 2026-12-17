import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';
import ts from 'typescript';
import { focusManager, QueryClient, QueryObserver } from '@tanstack/react-query';

const require = createRequire(import.meta.url);

function harness(t) {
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
    'react-use-websocket': { default: (_, value) => { options = value; return {}; } },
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
  let cleanups = effects.map((effect) => effect());
  const unmount = () => cleanups.forEach((cleanup) => cleanup?.());
  t.after(() => { unmount(); client.clear(); focusManager.setFocused(undefined); });
  return {
    client, events, invalidations,
    emit(type, data = {}) { options.onMessage({ data: JSON.stringify({ type: 'event', event_type: type, data }) }); },
    raw(data) { options.onMessage({ data }); },
    unmount,
    remountEffects() { unmount(); cleanups = effects.map((effect) => effect()); },
  };
}

async function flushMicrotasks() {
  for (let i = 0; i < 20; i++) await Promise.resolve();
}

function slowObserver(t, h, initial = true) {
  let version = 0;
  let aborted = 0;
  const requests = [];
  const observer = new QueryObserver(h.client, {
    queryKey: ['teams', 'team-id', 'agents'],
    ...(initial ? { initialData: 0 } : {}),
    queryFn: ({ signal }) => new Promise((resolve, reject) => {
      const snapshot = version;
      requests.push({ resolve: () => resolve(snapshot), reject });
      signal.addEventListener('abort', () => { aborted++; reject(new Error('aborted')); });
    }),
  });
  const unsubscribe = observer.subscribe(() => {});
  t.after(unsubscribe);
  return { requests, setVersion(value) { version = value; }, get aborted() { return aborted; } };
}

test('slow query is not cancelled by continuous events and final dirty state is fetched', async (t) => {
  const h = harness(t);
  const slow = slowObserver(t, h);
  for (let i = 1; i <= 10; i++) {
    slow.setVersion(i);
    h.emit('agent.updated');
    t.mock.timers.tick(100);
    await flushMicrotasks();
  }
  assert.equal(slow.aborted, 0);
  assert.equal(slow.requests.length, 1);
  slow.requests[0].resolve();
  await flushMicrotasks();
  t.mock.timers.tick(3000);
  assert.equal(slow.requests.length, 2);
  slow.requests[1].resolve();
  await flushMicrotasks();
  assert.equal(h.client.getQueryData(['teams', 'team-id', 'agents']), 10);
  t.mock.timers.tick(10000);
  await flushMicrotasks();
  assert.equal(slow.requests.length, 2);
});

test('event during initial query gets one fresh follow-up without cancellation', async (t) => {
  const h = harness(t);
  const slow = slowObserver(t, h, false);
  slow.setVersion(1);
  h.emit('agent.updated');
  t.mock.timers.tick(200);
  assert.equal(slow.requests.length, 1);
  slow.requests[0].resolve();
  await flushMicrotasks();
  t.mock.timers.tick(3000);
  assert.equal(slow.requests.length, 2);
  slow.requests[1].resolve();
  await flushMicrotasks();
  assert.equal(h.client.getQueryData(['teams', 'team-id', 'agents']), 1);
  assert.equal(slow.aborted, 0);
});

test('hung refresh is bounded and a later event can start a fresh request', async (t) => {
  const h = harness(t);
  const slow = slowObserver(t, h);
  h.emit('agent.updated');
  t.mock.timers.tick(200);
  assert.equal(slow.requests.length, 1);
  t.mock.timers.tick(30000);
  await flushMicrotasks();
  assert.equal(slow.aborted, 1);
  assert.equal(h.client.isFetching(), 0);
  slow.setVersion(2);
  h.emit('agent.updated');
  t.mock.timers.tick(200);
  assert.equal(slow.requests.length, 2);
  slow.requests[1].resolve();
  await flushMicrotasks();
  assert.equal(h.client.getQueryData(['teams', 'team-id', 'agents']), 2);
  t.mock.timers.tick(60000);
  await flushMicrotasks();
  assert.equal(slow.requests.length, 2);
});

test('a query ignoring abort cannot pin the refresh prefix or overwrite newer data', async (t) => {
  const h = harness(t);
  const requests = [];
  const observer = new QueryObserver(h.client, {
    queryKey: ['teams', 'ignores-abort'], initialData: 0,
    queryFn: () => new Promise((resolve) => requests.push(resolve)),
  });
  const unsubscribe = observer.subscribe(() => {});
  t.after(unsubscribe);
  h.emit('team.updated');
  t.mock.timers.tick(200);
  t.mock.timers.tick(30000);
  await flushMicrotasks();
  assert.equal(h.client.isFetching(), 0);
  h.emit('team.updated');
  t.mock.timers.tick(200);
  assert.equal(requests.length, 2);
  requests[1](2);
  await flushMicrotasks();
  requests[0](1);
  await flushMicrotasks();
  assert.equal(h.client.getQueryData(['teams', 'ignores-abort']), 2);
});

test('refresh deadline does not cancel a newer request on a captured query key', async (t) => {
  const h = harness(t);
  const slow = slowObserver(t, h);
  const requests = [];
  let aborted = 0;
  const key = ['teams', 'replacement'];
  const observer = new QueryObserver(h.client, {
    queryKey: key, initialData: 0,
    queryFn: ({ signal }) => new Promise((resolve, reject) => {
      requests.push(resolve);
      signal.addEventListener('abort', () => { aborted++; reject(new Error('aborted')); });
    }),
  });
  const unsubscribe = observer.subscribe(() => {});
  t.after(unsubscribe);
  h.emit('team.updated');
  t.mock.timers.tick(200);
  requests[0](1);
  await flushMicrotasks();
  const newer = h.client.refetchQueries({ queryKey: key, exact: true });
  assert.equal(requests.length, 2);
  t.mock.timers.tick(30000);
  await flushMicrotasks();
  assert.equal(slow.aborted, 1);
  assert.equal(aborted, 0);
  requests[1](2);
  await newer;
  assert.equal(h.client.getQueryData(key), 2);
});

test('unmount removes the refresh deadline without cancelling a shared query', async (t) => {
  const h = harness(t);
  const slow = slowObserver(t, h);
  h.emit('team.updated');
  t.mock.timers.tick(200);
  h.unmount();
  t.mock.timers.tick(60000);
  await flushMicrotasks();
  assert.equal(slow.aborted, 0);
  assert.equal(slow.requests.length, 1);
  slow.requests[0].resolve();
  await flushMicrotasks();
});

test('unmount while dirty fetch is pending cannot schedule a follow-up', async (t) => {
  const h = harness(t);
  const slow = slowObserver(t, h);
  h.emit('agent.updated');
  t.mock.timers.tick(200);
  h.emit('agent.updated');
  h.unmount();
  slow.requests[0].resolve();
  await flushMicrotasks();
  t.mock.timers.tick(10000);
  assert.equal(slow.requests.length, 1);
});

test('failed dirty fetch gets one event-driven follow-up, not an endless retry', async (t) => {
  const h = harness(t);
  const slow = slowObserver(t, h);
  h.emit('agent.updated');
  t.mock.timers.tick(200);
  h.emit('agent.updated');
  t.mock.timers.tick(200);
  slow.requests[0].reject(new Error('offline'));
  await flushMicrotasks();
  t.mock.timers.tick(3000);
  assert.equal(slow.requests.length, 2);
  slow.requests[1].reject(new Error('still offline'));
  await flushMicrotasks();
  t.mock.timers.tick(10000);
  assert.equal(slow.requests.length, 2);
});

test('inactive background fetch does not create an event refresh loop', async (t) => {
  const h = harness(t);
  let finish;
  const fetch = h.client.fetchQuery({
    queryKey: ['teams', 'inactive'],
    queryFn: () => new Promise((resolve) => { finish = resolve; }),
  });
  h.emit('team.updated');
  t.mock.timers.tick(200);
  await flushMicrotasks();
  t.mock.timers.tick(10000);
  await flushMicrotasks();
  assert.equal(h.invalidations.filter((key) => key === 'teams').length, 1);
  finish([]);
  await fetch;
});

test('Strict Mode remount isolates pending request settlement from the old effect', async (t) => {
  const h = harness(t);
  const slow = slowObserver(t, h);
  h.emit('agent.updated');
  t.mock.timers.tick(200);
  h.emit('agent.updated');
  h.remountEffects();
  slow.setVersion(2);
  h.emit('agent.updated');
  t.mock.timers.tick(200);
  assert.equal(slow.requests.length, 1);
  slow.requests[0].resolve();
  await flushMicrotasks();
  t.mock.timers.tick(3000);
  assert.equal(slow.requests.length, 2);
  slow.requests[1].resolve();
  await flushMicrotasks();
  t.mock.timers.tick(10000);
  assert.equal(slow.requests.length, 2);
  assert.equal(h.client.getQueryData(['teams', 'team-id', 'agents']), 2);
});

test('cc burst preserves every event and refetches the active AgentLive batch once', async (t) => {
  const h = harness(t);
  let requests = 0;
  const observer = new QueryObserver(h.client, {
    queryKey: ['team-live-agents', null], initialData: [],
    queryFn: async () => { requests++; return []; },
  });
  const unsubscribe = observer.subscribe(() => {});
  t.after(unsubscribe);
  for (let i = 0; i < 20; i++) {
    h.emit('cc.tool_use', { sequence: i });
    await Promise.resolve();
    await Promise.resolve();
  }
  assert.equal(h.events.length, 20);
  assert.deepEqual(h.events.map((event) => event.data.sequence), Array.from({ length: 20 }, (_, i) => i));
  assert.equal(h.invalidations.length, 0);
  t.mock.timers.tick(200);
  await Promise.resolve();
  assert.deepEqual(h.invalidations.sort(), ['activities', 'events', 'team-dashboard-summary', 'team-live-agents', 'teams']);
  assert.equal(requests, 1);
});

test('overlapping cc, agent and task events deduplicate without project metadata', (t) => {
  const h = harness(t);
  ['cc.tool_use', 'agent.updated', 'task.updated'].forEach((type) => h.emit(type));
  t.mock.timers.tick(200);
  assert.deepEqual(h.invalidations.sort(), ['activities', 'events', 'project-task-wall', 'task-wall', 'tasks', 'team-dashboard-summary', 'team-live-agents', 'teams']);
});

test('tool calls that never stop refresh the event list once per interval, the last one included', async (t) => {
  const h = harness(t);
  const eventRefreshes = () => h.invalidations.filter((key) => key === 'events').length;
  for (let i = 0; i < 600; i++) {
    h.emit('cc.tool_use');
    t.mock.timers.tick(50);
    await flushMicrotasks();
  }
  assert.equal(h.events.length, 600);
  assert.equal(eventRefreshes(), 2, 'thirty seconds of events: at once, then after twenty seconds');
  t.mock.timers.tick(20_000);
  await flushMicrotasks();
  assert.equal(eventRefreshes(), 3);
  t.mock.timers.tick(60_000);
  await flushMicrotasks();
  assert.equal(eventRefreshes(), 3);
});

test('a hidden page fetches nothing and catches up once when it is shown again', async (t) => {
  const h = harness(t);
  let requests = 0;
  const observer = new QueryObserver(h.client, {
    queryKey: ['team-dashboard-summary', null], initialData: [],
    queryFn: async () => { requests++; return []; },
  });
  t.after(observer.subscribe(() => {}));

  h.emit('agent.status_changed');
  focusManager.setFocused(false);
  for (let i = 0; i < 100; i++) {
    h.emit(i % 2 ? 'cc.tool_use' : 'agent.status_changed');
    t.mock.timers.tick(1000);
    await flushMicrotasks();
  }
  assert.deepEqual(h.invalidations, [], 'a refresh already scheduled waits as well');
  assert.equal(h.events.length, 101, 'events are still recorded');

  focusManager.setFocused(true);
  await flushMicrotasks();
  assert.deepEqual(h.invalidations.sort(), ['activities', 'events', 'team-dashboard-summary', 'team-live-agents', 'teams']);
  assert.equal(requests, 1);
  t.mock.timers.tick(60_000);
  await flushMicrotasks();
  assert.equal(requests, 1);
});

test("the catch-up joins TanStack Query's own refetch of stale data on return", async (t) => {
  const h = harness(t);
  h.client.mount();
  t.after(() => h.client.unmount());
  let requests = 0;
  const observer = new QueryObserver(h.client, {
    queryKey: ['events', {}], staleTime: 0, initialData: [],
    queryFn: async () => { requests++; return []; },
  });
  t.after(observer.subscribe(() => {}));
  await flushMicrotasks();
  requests = 0;
  focusManager.setFocused(false);
  h.emit('cc.tool_use');
  t.mock.timers.tick(60_000);
  focusManager.setFocused(true);
  await flushMicrotasks();
  t.mock.timers.tick(60_000);
  await flushMicrotasks();
  assert.equal(requests, 1);
});

test('unmount cancels pending refresh and ignores late callbacks', (t) => {
  const h = harness(t);
  h.emit('cc.tool_use');
  h.unmount();
  h.emit('cc.tool_complete');
  t.mock.timers.tick(1000);
  assert.deepEqual(h.invalidations, []);
});

test('Strict Mode effect cleanup and setup permits fresh events', (t) => {
  const h = harness(t);
  h.emit('team.updated');
  h.remountEffects();
  h.emit('task.updated');
  t.mock.timers.tick(200);
  assert.deepEqual(h.invalidations.sort(), ['events', 'project-task-wall', 'task-wall', 'tasks', 'team-dashboard-summary']);
});

test('mixed event families refresh each applicable query group once', (t) => {
  const h = harness(t);
  ['team.updated', 'task.updated', 'agent.updated', 'meeting.updated', 'workflow.started', 'project.updated', 'cc.tool_use', 'other'].forEach((type) => h.emit(type));
  h.raw('{bad');
  h.raw(JSON.stringify({ type: 'ack' }));
  t.mock.timers.tick(200);
  assert.equal(h.events.length, 8);
  assert.deepEqual(h.invalidations.sort(), ['activities', 'events', 'meetings', 'project-task-wall', 'projects', 'task-wall', 'tasks', 'team-dashboard-summary', 'team-live-agents', 'team-names', 'teams', 'workflows']);
});

for (const [type, prefixes] of Object.entries({
  'team.updated': ['events', 'team-dashboard-summary', 'team-live-agents', 'team-names', 'teams'],
  'task.updated': ['events', 'project-task-wall', 'task-wall', 'tasks', 'team-dashboard-summary'],
  'task.failed': ['events', 'failure-events', 'project-task-wall', 'task-wall', 'tasks', 'team-dashboard-summary'],
  'decision.logged': ['decisions', 'events'],
  'agent.updated': ['activities', 'events', 'team-dashboard-summary', 'team-live-agents', 'teams'],
  'meeting.updated': ['events', 'meetings'],
  'workflow.started': ['events', 'workflows'],
  'project.updated': ['events', 'project-task-wall', 'projects'],
  'cc.tool_use': ['activities', 'events', 'team-dashboard-summary', 'team-live-agents', 'teams'],
  other: ['events'],
})) {
  test(`${type} does not widen query scope`, (t) => {
    const h = harness(t);
    h.emit(type);
    t.mock.timers.tick(200);
    assert.deepEqual(h.invalidations.sort(), prefixes);
  });
}

test('a burst of task events refreshes the project task wall once per interval, the last one included', async (t) => {
  const h = harness(t);
  let requests = 0;
  const observer = new QueryObserver(h.client, {
    queryKey: ['project-task-wall', 'p1'], initialData: {},
    queryFn: async () => { requests++; return {}; },
  });
  const unsubscribe = observer.subscribe(() => {});
  t.after(unsubscribe);
  const wallRefreshes = () => h.invalidations.filter((key) => key === 'project-task-wall').length;
  h.emit('task.updated');
  t.mock.timers.tick(200);
  await flushMicrotasks();
  assert.equal(wallRefreshes(), 1);
  for (let i = 0; i < 10; i++) {
    h.emit('task.updated');
    t.mock.timers.tick(250);
    await flushMicrotasks();
  }
  assert.equal(wallRefreshes(), 1, 'events inside the interval wait for it');
  t.mock.timers.tick(500);
  await flushMicrotasks();
  assert.equal(wallRefreshes(), 2, 'the burst ends in one trailing refresh');
  assert.equal(requests, 2);
  t.mock.timers.tick(10000);
  await flushMicrotasks();
  assert.equal(wallRefreshes(), 2);
});

test('tool calls refresh workflow members and the summary every twenty seconds, live work every five', async (t) => {
  const h = harness(t);
  let members = ['first member'];
  const requests = { teams: 0, summary: 0, live: 0 };
  const watch = (name, queryKey) => {
    const observer = new QueryObserver(h.client, {
      queryKey, initialData: members, queryFn: async () => { requests[name]++; return members; },
    });
    t.after(observer.subscribe(() => {}));
  };
  const teamAgents = ['teams', 'workflow-team', 'agents'];
  watch('teams', teamAgents);
  watch('summary', ['team-dashboard-summary', null]);
  watch('live', ['team-live-agents', null]);

  // An existing workflow team does not record the parent as owner_session_id.
  members = [...members, 'second member'];
  h.emit('cc.tool_complete', { session_id: 'workflow-parent' });
  t.mock.timers.tick(200);
  await flushMicrotasks();
  assert.deepEqual(h.client.getQueryData(teamAgents), ['first member', 'second member']);
  assert.deepEqual(requests, { teams: 1, summary: 1, live: 1 });

  for (let i = 0; i < 19; i++) {
    h.emit('cc.tool_complete', { session_id: 'workflow-parent' });
    t.mock.timers.tick(1000);
    await flushMicrotasks();
  }
  assert.deepEqual(requests, { teams: 1, summary: 1, live: 4 });
  members = [...members, 'latest member'];
  h.emit('cc.tool_complete', { session_id: 'workflow-parent' });
  t.mock.timers.tick(1000);
  await flushMicrotasks();
  assert.deepEqual(requests, { teams: 2, summary: 2, live: 5 });
  assert.deepEqual(h.client.getQueryData(teamAgents), ['first member', 'second member', 'latest member']);
});

test('an agent update refreshes a workflow team during its CC cooldown', async (t) => {
  const h = harness(t);
  let requests = 0;
  const observer = new QueryObserver(h.client, {
    queryKey: ['teams', 'workflow-team', 'agents'],
    initialData: 0,
    queryFn: async () => ++requests,
  });
  t.after(observer.subscribe(() => {}));

  h.emit('cc.tool_complete', { session_id: 'workflow-parent' });
  t.mock.timers.tick(200);
  await flushMicrotasks();
  assert.equal(requests, 1);

  h.emit('cc.tool_complete', { session_id: 'workflow-parent' });
  t.mock.timers.tick(100);
  h.emit('agent.updated');
  t.mock.timers.tick(2900);
  await flushMicrotasks();
  assert.equal(requests, 2, 'three seconds for a state change, not the twenty of a tool call');

  t.mock.timers.tick(30_000);
  await flushMicrotasks();
  assert.equal(requests, 2);
});
