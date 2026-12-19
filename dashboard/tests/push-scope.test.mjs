// What a push brings stays within the scope a page asked the service for, and a connection that comes
// back brings every list a page shows up to date at once.
//
// The pages run as written (page-harness), their queries held on a real QueryClient that the real
// realtime hook refreshes (realtime-harness). The frames are the ones the service broadcasts
// (aiteam.api.ws.protocol: WSEvent, WSTablesChanged); the service answers each read within its scope.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { QueryObserver } from '@tanstack/react-query';
import { all, control, pageHarness, textOf } from './page-harness.mjs';
import { harness as realtime } from './realtime-harness.mjs';

const PROJECTS = { pA: 'Alpha', pB: 'Beta' };
const HEALTH = { failureCount: 0, data: { status: 'healthy', version: 'test', contract: { current: 99 } } };

async function settle() {
  for (let i = 0; i < 60; i++) await Promise.resolve();
}

/**
 * The service as the pages read it: two projects, a team in each, the events written in them. Each
 * write returns what a connected page is sent for it; each read is answered within its scope, as the
 * routes answer it (GET /api/events, /api/teams/dashboard/live-agents, /api/analytics/*).
 */
function fakeService() {
  const events = [];
  const members = [];
  const reads = [];
  let written = 0;
  // A minute back, then in the order written: recorded before any page draws, still fresh work.
  const start = Date.now() - 60_000;
  const now = () => new Date(start + written * 10).toISOString();
  const tables = (...names) => ({ type: 'changed', channel: 'tables', tables: names });
  const frame = (event) => ({ type: 'event', channel: event.source, event_type: event.type, data: event.data, timestamp: event.timestamp });
  const record = (project, type, data) => {
    written += 1;
    const event = { id: `e${written}`, type, source: `team:t-${project}`, data, timestamp: now(), project };
    events.push(event);
    return event;
  };
  const scoped = (project) => events.filter((event) => !project || event.project === project);
  const wire = ({ project: _project, ...member }) => ({
    origin_node: '', session_id: `s-${member.team_id}`, harness: 'claude-code', current_task: null, ctx_pct: null,
    ctx_tokens: null, ctx_window: null, ctx_tier: null, cc_tool_use_id: null, dispatch_title: `Sent ${member.name}`,
    last_step: null, ...member });

  return {
    events, reads,
    /** Every path read since `mark` (an index into reads). */
    readSince: (mark) => reads.slice(mark).map((path) => path.split('?')[0]),
    /** A task created in `project`, then started: the frames as the service sends them. */
    task(project, title) {
      // Its creation names the project; its status change only the task.
      const created = record(project, 'task.created', { project_id: project, task_id: `${title}-id`, title });
      const started = record(project, 'task.status_changed', {
        task_id: `${title}-id`, team_id: `t-${project}`, title, old_status: 'pending', new_status: 'running' });
      return [frame(created), frame(started), tables('tasks', 'events')];
    },
    /** A member of `project`'s team: working until it stops. */
    join(project, name, status = 'busy') {
      written += 1;
      members.push({ id: name, team_id: `t-${project}`, project, name, role: 'worker', status,
        last_active_at: now(), created_at: now() });
      return [tables('agents', 'teams')];
    },
    stop(name) {
      written += 1;
      Object.assign(members.find((member) => member.id === name), { status: 'offline', last_active_at: now() });
      return [tables('agents')];
    },
    read(path) {
      reads.push(path);
      const { pathname, searchParams: query } = new URL(path, 'http://service.test');
      const project = query.get('project_id') ?? '';
      if (pathname === '/api/events') {
        const rows = scoped(project).toReversed().slice(0, Number(query.get('limit') ?? 50));
        return { data: rows.map(({ project: _project, ...event }) => event), total: scoped(project).length };
      }
      if (pathname === '/api/teams/dashboard/live-agents') {
        const recent = Number(query.get('recent_members') ?? 0);
        return { success: true, data: Object.keys(PROJECTS).filter((id) => !project || id === project).map((id) => {
          const own = members.filter((member) => member.project === id);
          const others = own.filter((member) => member.status !== 'busy').toReversed().slice(0, recent);
          return { id: `t-${id}`, name: `t-${id}`, created_at: '2026-12-19T09:00:00Z', agent_count: own.length, leader_count: 0,
            agents: own.filter((member) => member.status === 'busy' || others.includes(member)).map(wire) };
        }) };
      }
      if (pathname === '/api/analytics/tool-usage') return { success: true, data: [{ tool_name: 'Bash', count: scoped(project).length }] };
      if (pathname === '/api/analytics/agent-productivity') {
        return { success: true, data: [], total: 0, total_activities: 0, limit: 20, offset: 0 };
      }
      if (pathname === '/api/analytics/timeline') return { success: true, data: [] };
      if (pathname === '/api/projects') {
        return { data: Object.entries(PROJECTS).map(([id, name]) => ({ id, name, created_at: '2026-12-01T00:00:00Z' })), total: 2 };
      }
      if (pathname === '/api/teams/dashboard/names') return { data: [], total: 0 };
      throw new Error(`not in this service: ${path}`);
    },
  };
}

/** A connected desk: the real realtime hook on a real client, set up as App sets it up. */
function desk(t) {
  const rt = realtime(t);
  rt.rules.pollPushedQueries(rt.client);
  rt.rules.followWorkingMembers(rt.client);
  const service = fakeService();
  /** What the service sends reaches the page. */
  const deliver = (frames) => frames.forEach((frame) => rt.raw(JSON.stringify(frame)));
  return { rt, service, deliver };
}

/**
 * A browser tab on `entry`: each render's queries are held on the desk's client as React holds them,
 * the ones a render no longer makes let go, and what the client holds is what the page is answered.
 */
function openTab(t, { rt, service }, entry, search) {
  const [file, name] = entry;
  const page = pageHarness({ entry: file, exportName: name, search,
    answer: (key) => (key[0] === 'health' ? HEALTH : { data: rt.client.getQueryData(key) }),
    api: async (path) => service.read(path) });
  const held = new Map();
  t.after(() => held.forEach((observer) => observer.destroy()));
  const { useWSStore } = page.load('stores/websocket.ts');
  return {
    page,
    /** Draws the page until it asks for nothing new, with what the hook took in from the service. */
    async show() {
      useWSStore.setState({ connected: true, events: rt.events.toReversed().slice(0, 200) });
      for (let round = 0; round < 5; round++) {
        const from = page.queries.length;
        page.render();
        const asked = new Map(page.queries.slice(from).filter(({ queryKey }) => queryKey[0] !== 'health')
          .map((query) => [JSON.stringify(query.queryKey), query]));
        let fresh = false;
        for (const [key, query] of asked) {
          if (held.has(key)) held.get(key).setOptions(query);
          else {
            const observer = new QueryObserver(rt.client, query);
            observer.subscribe(() => {});
            held.set(key, observer);
            fresh = true;
          }
        }
        for (const [key, observer] of held) if (!asked.has(key)) { observer.destroy(); held.delete(key); }
        await settle();
        if (!fresh) break;
      }
      return page.render();
    },
  };
}

const ACTIVITY = ['pages/ActivityPage.tsx', 'ActivityPage'];
const BOARD = ['pages/AgentLivePage.tsx', 'AgentLivePage'];

/** The rows of the activity page's list of events, each by what it says. */
function feedRows(tree) {
  return all(tree, (node) => node.props['data-event-row']).map(textOf);
}

/** The titles of `project`'s tasks the service holds, newest first. */
function titles(service, project) {
  return [...new Set(service.events.filter((event) => event.project === project).toReversed().map((event) => event.data.title))];
}

test("an activity page on one project lists that project's events only, whatever another project pushes", async (t) => {
  // Given a page on Alpha, and writes in both projects pushed as they happen
  const d = desk(t);
  d.rt.open();
  const tab = openTab(t, d, ACTIVITY, 'project=pA');
  await tab.show();
  for (const [project, title] of [['pA', 'alpha first'], ['pB', 'beta first'], ['pB', 'beta second']]) {
    d.deliver(d.service.task(project, title));
  }
  // When the page is drawn with every frame the hook took in, before its list is read again
  const before = feedRows(await tab.show()).join('\n');
  // Then nothing pushed is put in its list: not Beta's, nor a status change that names no project, nor Alpha's own
  assert.ok(!before.includes('beta'), before);
  assert.ok(!before.includes('alpha first'), 'what Alpha pushed comes with the read of its list, not before it');
  // When the pushes have its list read again
  t.mock.timers.tick(200);
  await settle();
  const rows = feedRows(await tab.show());
  // Then it is the service's answer for Alpha, as it stands
  assert.equal(rows.length, 2, rows.join('\n'));
  assert.ok(rows.every((row) => row.includes('alpha first')), rows.join('\n'));
  // And a page on every project shows what is pushed as it comes
  const everywhere = openTab(t, d, ACTIVITY, '');
  await everywhere.show();
  d.deliver(d.service.task('pB', 'beta third'));
  assert.ok(feedRows(await everywhere.show()).some((row) => row.includes('beta third')), 'live on every project');
});

test('two projects writing at once, the connection cut and back: each page keeps to its scope and every list it shows catches up', async (t) => {
  // Given Alpha's team of five (four at work), Beta's of two, an activity page on Alpha and the agent board on Alpha, its others unfolded
  const d = desk(t);
  const l = () => board.page.t.agentLive;
  ['a0', 'a1', 'a2', 'a3', 'a4'].forEach((name) => d.service.join('pA', name, name === 'a0' ? 'offline' : 'busy'));
  ['b1', 'b2'].forEach((name) => d.service.join('pB', name));
  d.rt.open();
  const activity = openTab(t, d, ACTIVITY, 'project=pA');
  const board = openTab(t, d, BOARD, 'project=pA');
  await activity.show();
  await board.show();
  control(board.page.render(), l().dormantSection(1)).props.onClick();
  await board.show();

  // When both projects write at once, every write pushed as it happens, and a member of each stops
  for (let i = 0; i < 24; i++) {
    const project = i % 2 ? 'pB' : 'pA';
    d.deliver(d.service.task(project, `${PROJECTS[project].toLowerCase()} ${i}`));
    if (i === 9) d.deliver(d.service.stop('a1'));
    if (i === 12) d.deliver(d.service.stop('b1'));
    t.mock.timers.tick(150 + (i % 5) * 70);
    await settle();
  }
  // and the connection is cut while both go on writing: a member stops, another comes and goes
  d.rt.close();
  for (let i = 24; i < 30; i++) d.service.task(i % 2 ? 'pB' : 'pA', `${i % 2 ? 'beta' : 'alpha'} ${i} unannounced`);
  d.service.stop('a2');
  d.service.join('pA', 'a5');
  d.service.stop('a5');
  t.mock.timers.tick(3_000);
  await settle();
  const back = d.service.reads.length;
  d.rt.open();
  t.mock.timers.tick(200);
  await settle();

  // Then at once, without waiting for a poll, every list the two pages show is read again
  const read = d.service.readSince(back);
  for (const path of ['/api/events', '/api/analytics/tool-usage', '/api/analytics/agent-productivity', '/api/analytics/timeline']) {
    assert.ok(read.includes(path), `${path} after the connection came back: ${read.join(' ')}`);
  }
  const membersReads = d.service.reads.slice(back).filter((path) => path.startsWith('/api/teams/dashboard/live-agents'));
  assert.ok(membersReads.some((path) => path.includes('recent_members=0')), 'the members at work');
  assert.ok(membersReads.some((path) => path.includes('recent_members=50')), 'the others, unfolded');

  // the board lists who works and who no longer does as the service has them, those that stopped while cut off included
  const shown = textOf(await board.show());
  assert.ok(shown.includes(l().dormantSection(4)), shown);
  for (const name of ['a0', 'a1', 'a2', 'a5', 'a3', 'a4']) assert.ok(shown.includes(`Sent ${name}`), `${name}: ${shown}`);

  // and the activity page on Alpha lists Alpha's events, the unannounced ones included, and nothing of Beta's
  const alpha = feedRows(await activity.show());
  assert.ok(alpha.length > 0 && alpha.every((row) => row.includes('alpha')), alpha.join('\n'));
  assert.deepEqual([...new Set(alpha.map((row) => row.match(/alpha \d+( unannounced)?/)[0]))], titles(d.service, 'pA'));

  // When the page is switched to Beta, and back
  for (const [project, word] of [['pB', 'beta'], ['pA', 'alpha']]) {
    const filter = all(activity.page.render(), (node) => node.props['data-select'] !== undefined && node.props.onValueChange)[0];
    filter.props.onValueChange(project);
    const rows = feedRows(await activity.show());
    // Then each lists its own, and only its own
    assert.ok(rows.length > 0 && rows.every((row) => row.includes(word)), `${project}: ${rows.join('\n')}`);
  }
});

test("the agent board's others take in a member that stops while it is open", async (t) => {
  // Given the board on Alpha with its others unfolded: three at work, one that stopped
  const d = desk(t);
  ['a0', 'a1', 'a2', 'a3'].forEach((name) => d.service.join('pA', name, name === 'a0' ? 'offline' : 'busy'));
  d.rt.open();
  const board = openTab(t, d, BOARD, 'project=pA');
  await board.show();
  const l = board.page.t.agentLive;
  control(board.page.render(), l.dormantSection(1)).props.onClick();
  await board.show();
  // When one of them stops, as the service announces it
  t.mock.timers.tick(10_000);
  d.deliver(d.service.stop('a2'));
  t.mock.timers.tick(5_200);
  await settle();
  t.mock.timers.tick(200);
  await settle();
  // Then it leaves those at work and joins the others at once, not at the next poll
  const shown = textOf(await board.show());
  assert.ok(shown.includes(l.dormantSection(2)), shown);
  assert.ok(shown.includes('Sent a2'), `the member that stopped is listed: ${shown}`);
});

test('App follows the members at work, as it follows the counts waiting on the user', () => {
  const app = readFileSync(new URL('../src/App.tsx', import.meta.url), 'utf8');
  assert.match(app, /^followWorkingMembers\(queryClient\);$/m);
});
