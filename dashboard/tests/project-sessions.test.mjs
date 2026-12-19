import assert from 'node:assert/strict';
import { test } from 'node:test';
import { React, all, control, event, pageHarness } from './page-harness.mjs';

const project = { id: 'project-one', name: 'Project One', description: '', created_at: '2026-10-01T10:00:00Z' };
const session = (id, state, extra = {}) => ({ name: id, session_id: id, model: 'observed-model',
  harness: 'codex', status: state === 'busy' ? 'busy' : state === 'idle' ? 'waiting' : state,
  activity_state: state, live: state === 'busy', status_source: 'db_observation', current_task: '',
  started_at: '2026-10-01T10:00:00Z', last_active_at: '2026-10-13T10:00:00Z',
  in_flight_tasks: 0, in_flight_task_ids: [], ...extra });

const finished = (team) => team.status === 'completed' || team.status === 'archived';
const runKind = (team) => team.config?.kind === 'session' || /^session-[0-9a-f]{8}$/.test(team.name) ? 'session'
  : team.config?.kind === 'workflow' || team.name.startsWith('workflow-') ? 'workflow' : 'team';
function sessionRunsFrom(teams) {
  const items = teams.filter((team) => team.project_id === project.id && finished(team))
    .map((team) => ({ kind: runKind(team), team, run: null, session: null, has_subagents: false }));
  return { items, total: items.length, next_cursor: null, complete: true };
}

function harness(options = {}) {
  const sessions = options.sessions ?? [session('current-codex-session', 'busy')];
  // Mirrors the summary route: leaders are the live busy sessions, sessions are capped
  // at 20 with every live session kept, session_count is the pre-cap total.
  const summary = options.summary ?? { sessions, session_count: sessions.length, sessions_truncated: false,
    sessions_complete: true, unattributed_running_tasks: 0,
    leaders: sessions.filter((s) => s.live === true && s.activity_state === 'busy') };
  const calls = [];
  const result = (data, error = null) => ({ data, error, isLoading: false });
  const mutation = { mutate: () => {}, reset: () => {}, isPending: false };
  const page = pageHarness({
    entry: 'pages/ProjectDetailPage.tsx', exportName: 'ProjectDetailPage', params: { projectId: project.id },
    search: options.search, lang: options.lang ?? 'zh',
    api: async (url) => { calls.push(url); return summary; },
    mocks: {
      // A status label is checked below as `>label</div>`: badges stay divs here, so that check still finds them.
      '@/components/ui/badge': { Badge: ({ className, children }) => React.createElement('div', { className }, children) },
      '@/api/projects': { useProject: () => result({ data: project }),
        useProjectSummary: () => ({ ...result(summary, options.error), isLoading: options.loading ?? false }) },
      '@/api/teams': { useActiveTeams: (projectId) => result(options.teamsMissing ? undefined : (options.teams ?? []).filter((team) =>
        team.project_id === projectId && team.status === 'active')) },
      '@/api/teamOverview': {
        mergeMembers: (live, recent) => [...live, ...(recent ?? [])],
        useLiveTeamAgents: (node, projectId) => {
          calls.push(['live-agents', projectId]);
          return result(options.liveMissing ? undefined : { data: options.liveTeams ?? [] });
        },
        useRecentMembers: (node, filters, enabled) => {
          calls.push(['recent-members', filters, enabled]);
          return result(enabled ? options.recentMembers ?? [] : undefined);
        },
      },
      // Finished teams come paged from /api/projects/{id}/session-runs; built here from
      // the same team fixtures the page used to filter client-side.
      '@/api/execution': { useProjectSessionRuns: (projectId, cursor, only) => {
        calls.push(['session-runs', projectId, cursor ?? null, only]);
        return result(options.sessionRuns ?? sessionRunsFrom(options.teams ?? []));
      } },
      '@/api/workflows': { useWorkflowAgents: () => result(options.workflowAgents ?? []),
        useWorkflow: (wfId) => result(options.workflowRuns?.[wfId]) },
      '@/api/agents': { useAgents: () => result({ data: [] }) },
      '@/api/tasks': { useRunTask: () => mutation }, '@/api/meetings': { useCreateMeeting: () => mutation },
      '@/api/activities': { useTeamActivities: () => result(options.activitiesMissing ? undefined : { data: [] }) },
      '@/api/decisions': { useDecisions: () => result({ data: [] }), useAgentIntents: () => result({ data: [] }) },
      '@/components/tasks/TaskWarnings': { TaskWarnings: () => null },
      '@/components/tasks/useTaskWriteWarnings': { useTaskWriteWarnings: () => ({
        warningNotice: null, recordWarnings: () => {}, dismissWarnings: () => {} }) },
      '@/components/ecosystem/EcosystemSettingsPanel': { EcosystemSettingsPanel: () => null },
      '@/components/usage-overview/UsageOverview': { UsageOverview: ({ project: whose, lead }) =>
        React.createElement('div', { 'data-usage-of': whose }, lead) },
      '@/components/workflows/RunStatus': { fmtDuration: () => '', RunStatusBadge: () => null },
      '@/components/agents/ToolCallStatus': {}, '@/components/shared/LiveIndicator': { LiveIndicator: () => null },
      '@/components/shared/useToast': { useToast: () => ({ showToast: () => {}, toastNode: null }) },
    },
  });
  return { t: page.t, queries: page.queries, calls, load: page.load, render: page.html, tree: () => page.render() };
}

/** A session's card that carries its own team: the session's name heads it, the team's name is on hover by its members. */
const merged = (html, label, teamName) => new RegExp(
  `<div class="d-sess-head">(?:(?!</article>)[\\s\\S])*?<h3 title="[^"]*">${label}</h3>(?:(?!</article>)[\\s\\S])*?<h3 title="${teamName}">`).test(html);

/** The heading of the sessions at work with its count. */
const current = (h, n) => `${h.t.projectDetail.currentSessions}<i class="num">${n}</i>`;

test('the usage tab shows this project and leads to the overview page', () => {
  const h = harness({ search: 'tab=usage' });
  const html = h.render();
  assert.ok(html.includes(`data-usage-of="${project.id}"`));
  assert.ok(html.includes(`href="/usage/overview?project=${project.id}"`));
  assert.ok(html.includes(h.t.projectDetail.tabUsage));
});

for (const lang of ['zh', 'en']) {
  test(`${lang}: records persist across busy, idle and offline without claiming completion`, () => {
    for (const state of ['busy', 'idle', 'offline', 'unknown']) {
      const h = harness({ lang, sessions: [session('codex-transition-record', state,
        state === 'idle' ? { status: 'busy', status_source: 'codex_rollout' } : {})] });
      const html = h.render();
      assert.ok(html.includes('codex-transition-record'), state);
      assert.ok(html.includes('Codex Leader'));
      assert.ok(html.includes(current(h, state === 'busy' ? 1 : 0)));
      if (state !== 'busy') {
        assert.ok(html.includes('<details'));
        assert.ok(html.includes(h.t.projectDetail.historySessions(1)));
        assert.ok(html.includes(state === 'idle' ? h.t.projectDetail.sessionIdle
          : state === 'offline' ? h.t.projectDetail.sessionOffline : h.t.projectDetail.sessionUnknown));
      }
      assert.ok(html.includes(h.t.projectDetail.sessionFirstObserved));
      assert.ok(html.includes(h.t.projectDetail.sessionLastActivity));
      assert.ok(!html.includes(`>${h.t.agentStatus.done}</div>`));
      assert.ok(!html.includes(`>${h.t.agentStatus.finished}</div>`));
    }
  });
}

test('all harness records and independent session count remain visible with a completed session team', () => {
  const sessions = [session('native-codex-history', 'offline'),
    session('claude-idle-history', 'idle', { harness: 'claude-code', status_source: 'cc_registry' }),
    session('unlabelled-history', 'unknown', { harness: null })];
  const h = harness({ sessions, teams: [{ id: 'old-team', name: 'session-0123abcd', project_id: project.id,
    status: 'completed', config: { kind: 'session' }, created_at: project.created_at }] });
  const html = h.render();
  for (const s of sessions) assert.ok(html.includes(s.session_id));
  assert.ok(html.includes('Claude Leader') && html.includes('Codex Leader'));
  assert.ok(html.includes(h.t.projectDetail.sessionsCount));
  assert.ok(html.includes('<span>已记录会话 3</span>'));
  assert.ok(html.includes(h.t.projectDetail.historyTeamsTitle(1)));
  assert.ok(html.includes(h.t.projectDetail.sessionSourceRegistry));
});

test('linked tasks, known zero, unknown and unattributed project tasks have distinct displays', () => {
  const sessions = [session('known-zero', 'busy'), session('unknown-linkage', 'idle', { in_flight_tasks: null }),
    session('known-linkage', 'busy', { in_flight_tasks: 1, in_flight_task_ids: ['task-abcdef1234'] })];
  const h = harness({ summary: { sessions, session_count: 3, sessions_complete: true, unattributed_running_tasks: 4 } });
  const html = h.render();
  assert.ok(html.includes(h.t.projectDetail.unattributedRunningTasks(4)));
  assert.ok(html.includes(h.t.projectDetail.sessionCurrentTaskUnrecorded));
  const d = h.t.projectDetail;
  assert.match(html, new RegExp(`${d.inFlightTasks}</dt><dd[^>]*>0</dd>`));
  assert.ok(html.includes(`${d.inFlightTasks}: ${d.sessionUnknown}`));
  assert.ok(html.includes('task-abcdef1234'));
  assert.ok(!html.includes('/tasks/task-abcdef1234'));
  const missing = harness({ summary: { sessions, session_count: 3, sessions_complete: true } });
  assert.ok(missing.render().includes(missing.t.projectDetail.unattributedRunningTasksUnknown));
  // None unmatched is nothing to tell, and not the same as not knowing.
  const none = harness({ summary: { sessions, session_count: 3, sessions_complete: true, unattributed_running_tasks: 0 } }).render();
  assert.ok(!none.includes(d.unattributedRunningTasksUnknown) && !none.includes(d.unattributedRunningTasks(0)));
});

test('an unrecorded current-task description does not deny known or unknown running-task attribution', () => {
  for (const lang of ['zh', 'en']) {
    for (const count of [1, null]) {
      const h = harness({ lang, sessions: [session('empty-current-task', 'busy', {
        current_task: '', in_flight_tasks: count, in_flight_task_ids: count === 1 ? ['task-linked'] : [],
      })] });
      const html = h.render();
      assert.ok(html.includes(lang === 'zh' ? '未记录当前任务' : 'Current task not recorded'), `${lang} ${count}`);
      assert.ok(!html.includes(lang === 'zh' ? '未关联任务' : 'No linked task'), `${lang} ${count}`);
      const value = count ?? h.t.projectDetail.sessionUnknown;
      assert.match(html, new RegExp(`${h.t.projectDetail.inFlightTasks}</dt><dd[^>]*>${value}</dd>`), `${lang} ${count}`);
      assert.equal(html.includes('title="task-linked"'), count === 1, `${lang} ${count}`);
    }
  }
});

test('API failure, unsupported sessions and loading do not fabricate zero sessions or no-current-work', () => {
  const cases = [{ error: new Error('summary unavailable') }, { summary: { session_count: 0, leaders: [] } },
    { loading: true, summary: {} }];
  for (const options of cases) {
    const h = harness(options);
    const html = h.render();
    assert.ok(html.includes(options.loading ? h.t.projectDetail.sessionsLoading : h.t.projectDetail.sessionsUnavailable));
    assert.ok(html.includes('<span>已记录会话 —</span>'));
    assert.ok(!html.includes(h.t.projectDetail.noLeaderYet));
  }
});

test('partial records show the collection gap while retaining records', () => {
  const h = harness({ summary: { sessions: [session('partial-record', 'unknown')], session_count: 1,
    sessions_complete: false, unattributed_running_tasks: null } });
  const html = h.render();
  assert.ok(html.includes('role="alert"'));
  assert.ok(html.includes(h.t.projectDetail.sessionsIncomplete));
  assert.ok(html.includes('partial-record'));
});

test('stale registry busy is retained as unconfirmed history, never current working', () => {
  for (const lang of ['zh', 'en']) {
    for (const activityState of ['busy', 'unknown']) {
      const h = harness({ lang, sessions: [session('stale-registry-session', activityState, {
        status: 'busy', live: false, status_source: 'cc_registry', last_active_at: '2026-10-01T10:00:00Z',
      })] });
      const html = h.render();
      assert.ok(html.includes('stale-registry-session'));
      assert.ok(html.includes(current(h, 0)));
      assert.ok(!html.includes(current(h, 1)));
      assert.ok(html.includes(h.t.projectDetail.historySessions(1)));
      assert.ok(html.includes(h.t.projectDetail.sessionStaleBusy));
      assert.ok(html.includes(h.t.projectDetail.sessionSourceRegistry));
      assert.ok(!html.includes(`>${h.t.agentStatus.busy}</div>`));
    }
  }
  const missing = harness({ sessions: [session('missing-live-evidence', 'busy', { live: undefined })] });
  assert.ok(missing.render().includes(current(missing, 0)));
});

test('summary hook remains project scoped and periodically refreshes state transitions', async () => {
  const h = harness();
  const api = h.load('api/projects.ts');
  api.useProjectSummary(project.id);
  api.useProjectSummary('');
  const query = h.queries[0];
  assert.deepEqual(query.queryKey, ['projects', project.id, 'summary']);
  assert.equal(query.refetchInterval, 30_000);
  assert.equal(query.enabled, true);
  assert.equal(h.queries[1].enabled, false);
  await query.queryFn();
  assert.equal(h.calls[0], '/api/projects/project-one/summary');
});

// Keep the project page coupled to the real shared display component, so removing
// an obsolete page cannot silently drop workflow names or their tracing IDs.
test('completed workflow teams retain run names and tracing IDs on the project page', () => {
  const h = harness({ teams: [{ id: 'history-workflow', name: 'workflow-observed-run',
    project_id: project.id, status: 'completed', config: { kind: 'workflow' }, created_at: project.created_at }],
    workflowRuns: { 'observed-run': { name: 'Historical review workflow' } } });
  const html = h.render();
  assert.ok(html.includes('Historical review workflow'));
  assert.match(html, /font-mono[^>]*>observed-run<\/span>/);
});

test('an active team card counts every member from one answer for the whole project', () => {
  const member = (id, extra = {}) => ({ id, team_id: 'team-a', name: id, role: 'builder', status: 'busy',
    last_active_at: new Date().toISOString(), created_at: project.created_at, ...extra });
  const team = (id, config) => ({ id, name: id, project_id: project.id, status: 'active', config, created_at: project.created_at });
  const h = harness({
    teams: [team('team-a', { kind: 'session' }), team('team-b', { kind: 'session' })],
    liveTeams: [
      { id: 'team-a', name: 'team-a', agent_count: 302, leader_count: 1,
        agents: [member('WORKING'), member('THE_LEADER', { role: 'leader' })] },
      { id: 'team-b', name: 'team-b', agent_count: 1, leader_count: 1, agents: [] },
    ],
  });
  const html = h.render();
  assert.ok(html.includes('WORKING') && !html.includes('THE_LEADER'));
  assert.ok(html.includes(h.t.projectDetail.memberCountSession(1, 301)));
  assert.ok(html.includes(h.t.projectDetail.historyMembers(300)), 'members not listed are still counted');
  assert.ok(html.includes(h.t.projectDetail.noMembers), 'a leader alone is no member');
  assert.deepEqual(h.calls.filter(([name]) => name === 'live-agents').map(([, projectId]) => projectId),
    [project.id, project.id], 'the same query for both cards');
  assert.ok(h.calls.filter(([name]) => name === 'recent-members').every(([, , enabled]) => !enabled));
});

test('what could not be fetched is not shown as none', () => {
  const teams = [{ id: 'team-a', name: 'team-a', project_id: project.id, status: 'active', config: {}, created_at: project.created_at }];
  for (const lang of ['zh', 'en']) {
    const lost = harness({ lang, teams, liveMissing: true, activitiesMissing: true });
    const html = lost.render();
    assert.equal(html.split(lost.t.common.notLoaded).length - 1, 1, 'the members (the activity table is folded)');
    for (const none of [lost.t.projectDetail.noMembers, lost.t.projectDetail.noActivity, lost.t.projectDetail.memberCount(0)]) {
      assert.ok(!html.includes(none), none);
    }
    const noTeams = harness({ lang, teamsMissing: true });
    const page = noTeams.render();
    assert.ok(page.includes(noTeams.t.common.notLoaded) && !page.includes(noTeams.t.projectDetail.noActiveTeams));
  }
});

test("a workflow team's card asks for its own latest members, which its run can call working", () => {
  const h = harness({
    teams: [{ id: 'team-w', name: 'workflow-live-run', project_id: project.id, status: 'active',
      config: { kind: 'workflow' }, created_at: project.created_at }],
    workflowRuns: { 'live-run': { wf_id: 'live-run', name: 'Live review workflow', status: 'running', summary: 'RUN_SUMMARY' } },
    workflowAgents: [{ cc_agent_id: 'cc-1', label: 'REVIEW_STAGE', state: 'running' }],
    liveTeams: [{ id: 'team-w', name: 'workflow-live-run', agent_count: 1, leader_count: 0, agents: [] }],
    recentMembers: [{ id: 'm1', team_id: 'team-w', name: 'wf-cc-1', role: 'workflow-subagent', status: 'offline',
      cc_tool_use_id: 'cc-1', last_active_at: new Date().toISOString(), created_at: project.created_at }],
  });
  const html = h.render();
  assert.ok(html.includes('RUN_SUMMARY') && html.includes('href="/workflows/live-run"'));
  assert.ok(html.includes('REVIEW_STAGE'), 'shown as working, not folded into the past members');
  assert.deepEqual(h.calls.find(([name]) => name === 'recent-members'),
    ['recent-members', { projectId: project.id, teamId: 'team-w' }, true]);
});

// leaders only carries live busy sessions; an idle owner between turns must keep
// its CEO title on the session team instead of falling back to the raw team name.
test('session team titles resolve the owner from all recorded sessions, not only busy leaders', () => {
  const owner = '0b0b0b0b-0000-4000-8000-00000000b0b0';
  const sessionTeam = (status) => ({ id: `team-${status}`, name: 'session-0b0b0b0b', project_id: project.id,
    status, config: { kind: 'session', owner_session_id: owner }, created_at: project.created_at });
  // The session's name is shown; the team's own name only on hover.
  const teamTitled = (html) => /<span class="line-clamp-2 break-words" title="CEO-bravo\ssession-0b0b0b0b">CEO-bravo<\/span>/.test(html);
  // A current session's own team is drawn inside the session's card: the session's name heads it, the team name is on hover by its members.
  const titled = (html) => teamTitled(html) || merged(html, 'CEO-bravo', 'session-0b0b0b0b');
  for (const lang of ['zh', 'en']) {
    for (const state of ['busy', 'idle', 'offline']) {
      for (const status of ['active', 'completed']) {
        const sessions = [session(owner, state, { name: 'CEO-bravo', harness: 'claude-code', status_source: 'cc_registry' })];
        const h = harness({ lang, sessions, teams: [sessionTeam(status)] });
        const html = h.render();
        assert.ok(titled(html), `${lang} ${state} ${status}`);
      }
    }
  }
  // Older APIs without sessions still resolve through leaders.
  const legacy = harness({ summary: { leaders: [session(owner, 'busy', { name: 'CEO-bravo' })] },
    teams: [sessionTeam('active')] });
  assert.ok(titled(legacy.render()));
  // An unknown owner keeps the raw team name rather than borrowing another session.
  const unmatched = harness({ sessions: [session('ffffffff-other', 'idle', { name: 'CEO-other' })],
    teams: [sessionTeam('active')] });
  const html = unmatched.render();
  assert.ok(!titled(html) && !/<span>CEO-other<\/span><span[^>]*>session-0b0b0b0b/.test(html));
  assert.ok(html.includes('session-0b0b0b0b'));
});

const historySection = (html) => html.match(/<details[^>]*data-section="session-history"[\s\S]*?<\/details>/)?.[0] ?? '';

test('a live busy session is shown as current work and never repeated in the history section', () => {
  for (const lang of ['zh', 'en']) {
    const sessions = [session('live-busy-session', 'busy', { harness: 'claude-code', status_source: 'cc_registry' }),
      session('idle-history-session', 'idle', { last_active_at: '2026-10-13T09:00:00Z' })];
    const h = harness({ lang, sessions });
    const html = h.render();
    const history = historySection(html);
    assert.ok(html.includes(current(h, 1)));
    assert.ok(html.indexOf('live-busy-session') < html.indexOf('data-section="session-history"'));
    assert.ok(history.includes(h.t.projectDetail.historySessions(1)));
    assert.ok(history.includes('idle-history-session'));
    assert.ok(!history.includes('live-busy-session'));
  }
});

test('a capped session list shows the latest history records out of the pre-cap total', () => {
  const minute = (offset) => new Date(Date.UTC(2026, 9, 13, 10, 0) - offset * 60_000).toISOString();
  const live = [0, 1].map((index) => session(`live-${index}`, 'busy', { last_active_at: minute(index) }));
  const recent = Array.from({ length: 18 }, (_, index) => session(`recent-${index}`, index % 2 ? 'offline' : 'idle',
    { last_active_at: minute(10 + index) }));
  const sessions = [...live, ...recent];
  for (const lang of ['zh', 'en']) {
    const h = harness({ lang, summary: { sessions, session_count: 35, sessions_truncated: true, sessions_complete: true,
      unattributed_running_tasks: 0, leaders: live } });
    const html = h.render();
    const history = historySection(html);
    assert.ok(html.includes(current(h, 2)));
    assert.ok(history.includes(h.t.projectDetail.historySessionsTruncated(18, 33)), lang);
    assert.ok(!history.includes(h.t.projectDetail.historySessions(18)));
    assert.ok(html.includes(`<span>${h.t.projectDetail.sessionsCount} 35</span>`));
    for (const s of recent) assert.ok(history.includes(s.session_id));
  }
  const zh = harness({ summary: { sessions, session_count: 35, sessions_truncated: true, sessions_complete: true,
    unattributed_running_tasks: 0, leaders: live } }).render();
  assert.ok(zh.includes('其他会话记录（最近 18 个，共 33 个）'));
  const en = harness({ lang: 'en', summary: { sessions, session_count: 35, sessions_truncated: true,
    sessions_complete: true, unattributed_running_tasks: 0, leaders: live } }).render();
  assert.ok(en.includes('Other Session Records (latest 18 of 33)'));
  // An uncapped list keeps the plain count.
  const full = harness({ sessions });
  const fullHistory = historySection(full.render());
  assert.ok(fullHistory.includes(full.t.projectDetail.historySessions(18)));
  assert.ok(!fullHistory.includes('，共 '));
});

test('every status source the backend emits has its own evidence label', () => {
  const labels = { db_observation: 'sessionSourceDatabase', cc_registry: 'sessionSourceRegistry',
    codex_rollout: 'sessionSourceRollout', activity_only: 'sessionSourceActivity', identity_only: 'sessionSourceIdentity' };
  for (const lang of ['zh', 'en']) {
    for (const [source, key] of Object.entries(labels)) {
      const h = harness({ lang, sessions: [session(`source-${source}`, 'idle', { status_source: source })] });
      const html = h.render();
      assert.ok(html.includes(`${h.t.projectDetail.sessionStateSource}: ${h.t.projectDetail[key]}`), `${lang} ${source}`);
    }
    const h = harness({ lang, sessions: [session('source-unrecognised', 'idle', { status_source: 'future_source' })] });
    assert.ok(h.render().includes(`${h.t.projectDetail.sessionStateSource}: ${h.t.projectDetail.sessionUnknown}`));
  }
});

// Finished sessions carry their summary from the server: subagent count, active time,
// output (Leader and subagents never added), the strip, last activity (read off the
// members, never "not recorded"), and the entry to the session's lanes.
test('session history rows show the summary, last activity and the lane entry in both languages', () => {
  const team = (id, sid) => ({ id, name: `session-${sid.slice(0, 8)}`, project_id: project.id, status: 'completed',
    config: { kind: 'session', owner_session_id: sid }, created_at: '2026-11-15T03:01:00Z' });
  const summary = (sid, count, extra = {}) => ({ session_id: sid, dispatches_total: count, active_ms: 11_520_000,
    leader_output_tokens: 9_300, subagent_output_tokens: count ? 204_000 : null, dispatches_attributed: count,
    unattributed_reasons: {},
    started_at: '2026-11-15T03:01:00Z', last_active_at: '2026-11-15T09:44:00Z', strip: [[0, 3], [5, 9]],
    strip_buckets: 24, ...extra });
  const workflow = { id: 'hist-wf', name: 'workflow-observed-run', project_id: project.id, status: 'completed',
    config: { kind: 'workflow' }, created_at: '2026-09-29T04:16:00Z' };
  const sessionRuns = { total: 37, next_cursor: 'page-2', complete: true, items: [
    { kind: 'session', team: team('hist-long', '0c0c0c0c-long'), run: null, session: summary('0c0c0c0c-long', 5),
      has_subagents: true },
    { kind: 'session', team: team('hist-short', '0d0d0d0d-short'), run: null,
      session: summary('0d0d0d0d-short', 0, { active_ms: 720_000 }), has_subagents: false },
    { kind: 'session', team: team('hist-unmeasured', '0e0e0e0e-unmeasured'), run: null,
      session: summary('0e0e0e0e-unmeasured', 2, { subagent_output_tokens: null, dispatches_attributed: 0,
        unattributed_reasons: { not_yet_measured: 2 } }),
      has_subagents: true },
    { kind: 'workflow', team: workflow, run: { wf_id: 'observed-run', status: 'completed', agent_count: 4,
      duration_ms: 1_789_000, completed_at: '2026-09-29T04:45:00Z' }, session: null, has_subagents: true },
  ] };
  for (const lang of ['zh', 'en']) {
    const h = harness({ lang, sessionRuns });
    const html = h.render();
    assert.ok(html.includes([h.t.execution.historySubagents(5), h.t.execution.historyActive('3h 12m'),
      h.t.execution.historySubagentOutput('204.0K')].join(' · ')), lang);
    assert.ok(html.includes([h.t.execution.historyNoSubagents, h.t.execution.historyActive('12m 0s'),
      h.t.execution.historyLeaderOutput('9.3K')].join(' · ')), lang);
    // An unmeasured sum is not zero, and says how much of it is measured.
    assert.ok(html.includes(h.t.execution.historySubagentOutput(h.t.execution.notMeasured)
      + h.t.execution.historyCoverage(0, 2)), lang);
    assert.ok(!html.includes(h.t.execution.historyCoverage(5, 5)), 'full coverage needs no note');
    for (const sid of ['0c0c0c0c-long', '0d0d0d0d-short']) assert.ok(html.includes(`href="/sessions/${sid}"`));
    assert.ok(html.includes('href="/workflows/observed-run"'));
    assert.ok(!html.includes(h.t.projectDetail.sessionTimeUnknownEnd));
    assert.ok(html.includes(`title="${h.t.projectDetail.sessionTimeRangeHint}"`));
    assert.ok(html.includes(h.t.projectDetail.historyTeamsTitle(37)));
    assert.ok(html.includes(`<span>${h.t.projectDetail.historyTeams} 37</span>`));
    assert.ok(html.includes(h.t.execution.onlyWithSubagents) && html.includes(h.t.execution.nextPage));
  }
  const queried = harness({ sessionRuns });
  queried.render();
  assert.deepEqual(queried.calls.filter((call) => call[0] === 'session-runs')[0], ['session-runs', project.id, null, false]);
});

// A session is named by the title its own host shows (the summary's and history rows'
// title); without one, the page keeps the name it showed before.
test('sessions are named by their host title, and keep their previous name without one', () => {
  const titled = 'aaaa0000-0000-4000-8000-00000000aaaa';
  const plain = 'bbbb0000-0000-4000-8000-00000000bbbb';
  const quiet = 'cccc0000-0000-4000-8000-00000000cccc';
  const older = 'dddd0000-0000-4000-8000-00000000dddd';
  const team = (sid, status) => ({ id: `team-${sid.slice(0, 4)}`, name: `session-${sid.slice(0, 8)}`,
    project_id: project.id, status, config: { kind: 'session', owner_session_id: sid }, created_at: project.created_at });
  const sessions = [
    session(titled, 'busy', { name: 'Leader', harness: 'claude-code', title: 'Fix the import path' }),
    session(plain, 'idle', { name: 'Codex Leader', title: null }),
    session(quiet, 'offline', { name: 'Codex Leader', title: 'Review the release notes' }),
  ];
  const sessionRuns = { total: 1, next_cursor: null, complete: true, items: [
    { kind: 'session', team: team(older, 'completed'), run: null, has_subagents: false,
      session: { session_id: older, title: 'An older session', dispatches_total: 0, dispatches_attributed: 0,
        unattributed_reasons: {}, subagent_output_tokens: null, leader_output_tokens: null, active_ms: 0,
        started_at: null, last_active_at: null, strip: [], strip_buckets: 24 } },
  ] };
  const named = (html, label, teamName) =>
    new RegExp(`<span class="line-clamp-2 break-words" title="${label}\\s${teamName}">${label}</span>`)
      .test(html) || merged(html, label, teamName);
  for (const lang of ['zh', 'en']) {
    const h = harness({ lang, sessions, teams: [team(titled, 'active')], sessionRuns });
    const html = h.render();
    const history = historySection(html);
    // The current session's card.
    assert.ok(html.indexOf('Fix the import path') < html.indexOf('data-section="session-history"'), lang);
    assert.ok(html.includes('title="Fix the import path"'), lang);
    assert.ok(!html.includes(`${h.t.agentLive.sessionLeader} · aaaa0000`), lang);
    // The history list: a title where the host has one, the previous name where it has none.
    assert.ok(history.includes('Review the release notes'), lang);
    assert.ok(history.includes('Codex Leader'), lang);
    // The session team's card and a finished session row older than the summary's list.
    assert.ok(named(html, 'Fix the import path', 'session-aaaa0000'), lang);
    assert.ok(named(html, 'An older session', 'session-dddd0000'), lang);
  }
});

/** What a page shows as text: no markup, no attributes (a tooltip is not on the page until pointed at). */
const shownText = (html) => html.replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ');

test('a session and its members are told in plain words: no field names, whole ids or technical team names, each still on hover', () => {
  const sid = 'aaaa0000-0000-4000-8000-00000000aaaa';
  const quiet = 'bbbb0000-0000-4000-8000-00000000bbbb';
  const team = { id: 'team-s', name: 'session-aaaa0000', project_id: project.id, status: 'active',
    config: { kind: 'session', owner_session_id: sid }, created_at: project.created_at };
  const member = { id: 'm1', team_id: 'team-s', name: 'reviewer', role: 'builder', status: 'busy', harness: 'claude-code',
    current_task: 'Check the diff', last_active_at: new Date().toISOString(), created_at: project.created_at,
    ctx_pct: 42.5, ctx_tokens: 85000, ctx_tier: 'warn' };
  for (const lang of ['zh', 'en']) {
    const h = harness({ lang, teams: [team],
      sessions: [session(sid, 'busy', { name: 'Leader', harness: 'claude-code', title: 'Fix the import path',
        ctx_pct: 61.2, ctx_tokens: 122000, ctx_tier: 'warn' }), session(quiet, 'offline', { name: 'Codex Leader' })],
      summary: undefined,
      liveTeams: [{ id: 'team-s', name: 'session-aaaa0000', agent_count: 2, leader_count: 1, agents: [member] }] });
    const html = h.render();
    const text = shownText(html);
    for (const inner of ['ctx_watermark', 'ctx_', 'session-aaaa0000', sid, quiet, '记录依据', 'Where this comes from',
      '未归属会话的运行任务', 'Running tasks without a session', 'db_observation']) {
      assert.ok(!text.includes(inner), `${lang}: "${inner}" is on the page`);
    }
    // The short id is what is shown; the whole one, the team's own name and where the state came from are on hover.
    assert.ok(text.includes('aaaa0000') && text.includes('bbbb0000'), lang);
    assert.ok(html.includes(`title="${sid}"`) && html.includes(`title="${quiet}"`), lang);
    assert.match(html, /title="session-aaaa0000"/);
    assert.match(html, new RegExp(`title="${h.t.projectDetail.sessionStateSource}: [^"]+"`));
    // The context reading as words, coloured by its tier, with what it measures on hover.
    assert.ok(text.includes('61.2%') && text.includes(`${h.t.contextWatermark.label} 42.5%`), lang);
    assert.match(html, /data-ctx-tier="warn"[^>]*>/);
  }
});

test('tasks no session was matched to are said when there are some and when that is unknown, never as a zero', () => {
  const sessions = [session('one', 'busy')];
  for (const [count, says] of [[3, (d) => d.unattributedRunningTasks(3)], [null, (d) => d.unattributedRunningTasksUnknown]]) {
    const h = harness({ summary: { sessions, session_count: 1, sessions_complete: true, unattributed_running_tasks: count } });
    assert.ok(shownText(h.render()).includes(says(h.t.projectDetail)), String(count));
  }
});

test('a team card stays itself when its session goes from busy to idle: the open dialog and its draft are kept', () => {
  const sid = 'aaaa1111-0000-4000-8000-00000000aaaa';
  const team = { id: 'team-s', name: 'session-aaaa1111', project_id: project.id, status: 'active',
    config: { kind: 'session', owner_session_id: sid }, created_at: project.created_at };
  const working = session(sid, 'busy', { harness: 'claude-code' });
  const h = harness({ teams: [team], sessions: [working] });
  const d = h.t.projectDetail;
  const draftOf = (tree) => all(tree, (node) => node.type === 'input' && node.props.required)[0]?.props.value;
  control(h.tree(), d.runTask).props.onClick();
  all(h.tree(), (node) => node.type === 'input' && node.props.required)[0].props.onChange(event('Ship the refund export'));
  assert.equal(draftOf(h.tree()), 'Ship the refund export');

  // The next summary: the session ended its turn, the team is still at work.
  Object.assign(working, { activity_state: 'idle', status: 'waiting', live: false });
  const after = h.tree();
  assert.ok(h.render().includes(`${d.currentSessions}<i class="num">0</i>`), 'the session is no longer at work');
  assert.equal(all(after, (node) => node.props.role === 'dialog').length, 1, 'the dialog stays open');
  assert.equal(draftOf(after), 'Ship the refund export');
  // And back: busy again, beside its session, the same card.
  Object.assign(working, { activity_state: 'busy', status: 'busy', live: true });
  assert.equal(draftOf(h.tree()), 'Ship the refund export');
});
