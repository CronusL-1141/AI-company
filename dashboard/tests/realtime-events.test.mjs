import assert from 'node:assert/strict';
import { test } from 'node:test';
import { focusManager, QueryObserver } from '@tanstack/react-query';
import { harness } from './realtime-harness.mjs';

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
  h.changed('teams');
  t.mock.timers.tick(200);
  t.mock.timers.tick(30000);
  await flushMicrotasks();
  assert.equal(h.client.isFetching(), 0);
  h.changed('teams');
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
  h.changed('teams');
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
  h.changed('teams');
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
  h.changed('teams');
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
    h.toolCall({ sequence: i });
    await Promise.resolve();
    await Promise.resolve();
  }
  assert.equal(h.events.length, 20);
  assert.deepEqual(h.events.map((event) => event.data.sequence), Array.from({ length: 20 }, (_, i) => i));
  assert.equal(h.invalidations.length, 0);
  t.mock.timers.tick(200);
  await Promise.resolve();
  assert.deepEqual(h.invalidations.sort(), ['activities', 'decisions', 'events', 'overview', 'team-live-agents', 'teams']);
  assert.equal(requests, 1);
});

test('events and tables naming the same families refresh each once', (t) => {
  const h = harness(t);
  h.toolCall();
  h.emit('agent.updated');
  h.emit('task.updated');
  h.changed('tasks', 'events');
  t.mock.timers.tick(200);
  assert.deepEqual(h.invalidations.sort(), ['activities', 'decisions', 'events', 'notices', 'overview', 'project-task-wall', 'task-wall', 'tasks', 'team-live-agents', 'teams']);
});

test('tool calls that never stop refresh the event list once per interval, the last one included', async (t) => {
  const h = harness(t);
  const eventRefreshes = () => h.invalidations.filter((key) => key === 'events').length;
  for (let i = 0; i < 600; i++) {
    h.toolCall();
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
    queryKey: ['overview'], initialData: [],
    queryFn: async () => { requests++; return []; },
  });
  t.after(observer.subscribe(() => {}));

  h.emit('agent.status_changed');
  focusManager.setFocused(false);
  for (let i = 0; i < 100; i++) {
    if (i % 2) h.toolCall();
    else h.emit('agent.status_changed');
    t.mock.timers.tick(1000);
    await flushMicrotasks();
  }
  assert.deepEqual(h.invalidations, [], 'a refresh already scheduled waits as well');
  assert.equal(h.events.length, 101, 'events are still recorded');

  focusManager.setFocused(true);
  await flushMicrotasks();
  assert.deepEqual(h.invalidations.sort(), ['activities', 'decisions', 'events', 'overview', 'team-live-agents', 'teams']);
  assert.equal(requests, 1);
  t.mock.timers.tick(60_000);
  await flushMicrotasks();
  assert.equal(requests, 1);
});

test('a connection that comes back refreshes everything at once, for the writes nobody told it of', async (t) => {
  const h = harness(t);
  h.open();
  t.mock.timers.tick(1_000);
  assert.deepEqual(h.invalidations, [], 'the first connection: the page has just loaded');
  h.changed('events', 'tasks');
  t.mock.timers.tick(200);
  await flushMicrotasks();
  h.close();
  t.mock.timers.tick(3_000);
  h.invalidations.length = 0;
  h.open();
  assert.deepEqual(h.invalidations.sort(), ['activities', 'briefings', 'decisions', 'events', 'meetings', 'notices', 'overview', 'project-task-wall', 'projects', 'reports', 'task-wall', 'tasks', 'team-live-agents', 'team-names', 'teams', 'workflows']);
});

test('a connection that comes back reads at once what polls; a read made on opening stays as read, a folded list waits', async (t) => {
  // Given a page holding lists of each kind: one only polled, one polled only while its read failed,
  // one read once on opening (usage), one folded, one pushed
  const h = harness(t);
  h.rules.pollPushedQueries(h.client);
  const reads = [];
  const hold = (queryKey, options = {}) => {
    const observer = new QueryObserver(h.client, { queryKey, initialData: 'opened', ...options,
      queryFn: async () => { reads.push(queryKey.join('/')); if (options.fails?.()) throw new Error('away'); return 'fresh'; } });
    t.after(observer.subscribe(() => {}));
    return observer;
  };
  let away = true;
  hold(['analytics', 'timeline', 'p1'], { refetchInterval: 60_000 });
  const plan = hold(['account-usage', 'k', 'plan'], { fails: () => away,
    refetchInterval: (query) => (query.state.status === 'error' ? 10_000 : false) });
  hold(['account-usage', 'k2', 'plan'], { refetchInterval: (query) => (query.state.status === 'error' ? 10_000 : false) });
  hold(['usage', 'series', 'p1'], { refetchOnMount: 'always' });
  hold(['team-recent-members', null, 'p1'], { refetchInterval: 30_000, enabled: false });
  hold(['tasks', 't1']);
  await plan.refetch();
  assert.equal(plan.getCurrentResult().status, 'error');
  h.open();
  h.close();
  reads.length = 0;
  away = false;
  // When the connection comes back
  h.open();
  t.mock.timers.tick(200);
  await flushMicrotasks();
  // Then what polls is read now, as is what is pushed; what was read on opening, and what is folded, is not
  assert.deepEqual(reads.sort(), ['account-usage/k/plan', 'analytics/timeline/p1', 'tasks/t1']);
  assert.equal(plan.getCurrentResult().data, 'fresh');
});

test("a project's reports follow its writes, come back with the connection after a failed read, and poll", async (t) => {
  const h = harness(t);
  // The latest reports of a project, as its pane asks for them: the first read fails, the service being away.
  const service = { up: false, saved: ['first'] };
  let reads = 0;
  const observer = new QueryObserver(h.client, {
    queryKey: ['reports', 'p1', '', 5],
    queryFn: async () => { reads++; if (!service.up) throw new Error('Failed to fetch'); return [...service.saved]; },
  });
  t.after(observer.subscribe(() => {}));
  await flushMicrotasks();
  assert.equal(observer.getCurrentResult().status, 'error');
  // When the service is back and the page connects again, then the list is read anew, without leaving the pane.
  h.open();
  h.close();
  service.up = true;
  h.open();
  t.mock.timers.tick(200);
  await flushMicrotasks();
  assert.deepEqual(observer.getCurrentResult().data, ['first']);
  // When a report is saved while the pane stays open, then the service's word on its table brings it.
  service.saved.unshift('second');
  t.mock.timers.tick(3_000);
  h.changed('reports');
  t.mock.timers.tick(200);
  await flushMicrotasks();
  assert.deepEqual(observer.getCurrentResult().data, ['second', 'first']);
  assert.equal(reads, 3);
  // What no message brings (another process wrote it) the minute's poll does.
  const { pollPushedQueries, FALLBACK_REFRESH_MS } = h.rules;
  pollPushedQueries(h.client);
  assert.equal(h.client.getQueryDefaults(['reports', 'p1', '', 5]).refetchInterval, FALLBACK_REFRESH_MS);
});

test('a page shown again is caught up at once, however recently it was refreshed', async (t) => {
  const h = harness(t);
  const refreshes = (family) => h.invalidations.filter((key) => key === family).length;
  h.changed('events', 'tasks');
  t.mock.timers.tick(200);
  await flushMicrotasks();
  assert.equal(refreshes('events'), 1);
  focusManager.setFocused(false);
  h.changed('events', 'tasks');
  t.mock.timers.tick(1_000);
  focusManager.setFocused(true);
  assert.deepEqual([refreshes('events'), refreshes('tasks')], [2, 2], 'not after the rest of twenty seconds');
  await flushMicrotasks();
  h.changed('events');
  t.mock.timers.tick(10_000);
  assert.equal(refreshes('events'), 2, 'from then on the interval holds again');
  t.mock.timers.tick(10_000);
  assert.equal(refreshes('events'), 3);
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
  h.toolCall();
  t.mock.timers.tick(60_000);
  focusManager.setFocused(true);
  await flushMicrotasks();
  t.mock.timers.tick(60_000);
  await flushMicrotasks();
  assert.equal(requests, 1);
});

test('unmount cancels pending refresh and ignores late callbacks', (t) => {
  const h = harness(t);
  h.toolCall();
  h.unmount();
  h.toolCall();
  t.mock.timers.tick(1000);
  assert.deepEqual(h.invalidations, []);
});

test('Strict Mode effect cleanup and setup permits fresh events', (t) => {
  const h = harness(t);
  h.changed('teams');
  h.remountEffects();
  h.changed('tasks');
  t.mock.timers.tick(200);
  assert.deepEqual(h.invalidations.sort(), ['notices', 'overview', 'project-task-wall', 'task-wall', 'tasks']);
});

test('events are recorded and other messages passed over', (t) => {
  const h = harness(t);
  ['team.updated', 'meeting.updated', 'other'].forEach((type) => h.emit(type));
  h.raw('{bad');
  h.raw(JSON.stringify({ type: 'ack' }));
  h.changed('sync_outbox');
  t.mock.timers.tick(200);
  assert.deepEqual(h.events.map((event) => event.type), ['team.updated', 'meeting.updated', 'other']);
  assert.deepEqual(h.invalidations, []);
});

for (const [type, prefixes] of Object.entries({
  'decision.logged': ['decisions'],
  'agent.updated': ['overview', 'team-live-agents', 'teams'],
})) {
  test(`${type} does not widen query scope`, (t) => {
    const h = harness(t);
    h.emit(type);
    t.mock.timers.tick(200);
    assert.deepEqual(h.invalidations.sort(), prefixes);
  });
}

test('a burst of task writes refreshes the project task wall once per interval, the last one included', async (t) => {
  const h = harness(t);
  let requests = 0;
  const observer = new QueryObserver(h.client, {
    queryKey: ['project-task-wall', 'p1'], initialData: {},
    queryFn: async () => { requests++; return {}; },
  });
  const unsubscribe = observer.subscribe(() => {});
  t.after(unsubscribe);
  const wallRefreshes = () => h.invalidations.filter((key) => key === 'project-task-wall').length;
  h.changed('tasks');
  t.mock.timers.tick(200);
  await flushMicrotasks();
  assert.equal(wallRefreshes(), 1);
  for (let i = 0; i < 10; i++) {
    h.changed('tasks');
    t.mock.timers.tick(250);
    await flushMicrotasks();
  }
  assert.equal(wallRefreshes(), 1, 'writes inside the interval wait for it');
  t.mock.timers.tick(500);
  await flushMicrotasks();
  assert.equal(wallRefreshes(), 2, 'the burst ends in one trailing refresh');
  assert.equal(requests, 2);
  t.mock.timers.tick(10000);
  await flushMicrotasks();
  assert.equal(wallRefreshes(), 2);
});

test('tool calls refresh workflow members and the overview every twenty seconds, live work every five', async (t) => {
  const h = harness(t);
  let members = ['first member'];
  const requests = { teams: 0, overview: 0, live: 0 };
  const watch = (name, queryKey) => {
    const observer = new QueryObserver(h.client, {
      queryKey, initialData: members, queryFn: async () => { requests[name]++; return members; },
    });
    t.after(observer.subscribe(() => {}));
  };
  const teamAgents = ['teams', 'workflow-team', 'agents'];
  watch('teams', teamAgents);
  watch('overview', ['overview']);
  watch('live', ['team-live-agents', null]);

  // An existing workflow team does not record the parent as owner_session_id.
  members = [...members, 'second member'];
  h.toolCall({ session_id: 'workflow-parent' });
  t.mock.timers.tick(200);
  await flushMicrotasks();
  assert.deepEqual(h.client.getQueryData(teamAgents), ['first member', 'second member']);
  assert.deepEqual(requests, { teams: 1, overview: 1, live: 1 });

  for (let i = 0; i < 19; i++) {
    h.toolCall({ session_id: 'workflow-parent' });
    t.mock.timers.tick(1000);
    await flushMicrotasks();
  }
  assert.deepEqual(requests, { teams: 1, overview: 1, live: 4 });
  members = [...members, 'latest member'];
  h.toolCall({ session_id: 'workflow-parent' });
  t.mock.timers.tick(1000);
  await flushMicrotasks();
  assert.deepEqual(requests, { teams: 2, overview: 2, live: 5 });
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

  h.toolCall({ session_id: 'workflow-parent' });
  t.mock.timers.tick(200);
  await flushMicrotasks();
  assert.equal(requests, 1);

  h.toolCall({ session_id: 'workflow-parent' });
  t.mock.timers.tick(100);
  h.emit('agent.updated');
  t.mock.timers.tick(2900);
  await flushMicrotasks();
  assert.equal(requests, 2, 'three seconds for a state change, not the twenty of a tool call');

  t.mock.timers.tick(30_000);
  await flushMicrotasks();
  assert.equal(requests, 2);
});
