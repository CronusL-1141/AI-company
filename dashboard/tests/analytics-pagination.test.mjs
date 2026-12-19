// The activity page's most active members are read a bounded page at a time, back to the first page
// when the scope changes, and back to the nearest page when a poll removes the one shown.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { all, control, pageHarness, textOf } from './page-harness.mjs';

const PAGE = 20;
const team = (id, projectId) => ({ id, name: id, description: '', project_id: projectId, status: 'active',
  config: {}, max_agents: 20, created_at: '2026-09-10T10:00:00Z' });
const project = (id) => ({ id, name: id, root_path: `/test/${id}`, description: '', created_at: '2026-09-10T10:00:00Z' });
// Rows and envelope follow GET /api/analytics/agent-productivity.
const row = (index) => ({ agent_id: `agent-${index}`, agent_name: `agent-${index}`, activity_count: 100 - index,
  tools_used: 3, last_active: '2026-10-13T10:00:00+00:00' });
const page = (total, offset, limit = PAGE) => ({ success: true, total, total_activities: total * 10, limit, offset,
  data: Array.from({ length: Math.max(0, Math.min(limit, total - offset)) }, (_, index) => row(offset + index)) });

function harness({ lang = 'zh', totals = () => 45 } = {}) {
  const requests = [];
  const answer = (key) => {
    if (key[0] === 'health') return { data: { contract: { current: 99 } } };
    if (key[0] === 'projects') return { data: { data: [project('project-one'), project('project-two')] } };
    if (key[0] === 'team-names') {
      const teams = [team('team-one', 'project-one'), team('team-two', 'project-two')].filter((item) => !key[1] || item.project_id === key[1]);
      return { data: { data: teams, total: teams.length } };
    }
    if (key[1] === 'agent-productivity') {
      const [, , teamId, projectId, offset, limit] = key;
      requests.push({ teamId, projectId, offset, limit });
      return { data: page(totals({ teamId, projectId }), offset, limit) };
    }
    if (key[1] === 'tool-usage') return { data: [{ tool_name: 'Bash', count: 30 }] };
    if (key[1] === 'timeline') return { data: [] };
    return {};
  };
  const h = pageHarness({ entry: 'pages/ActivityPage.tsx', exportName: 'ActivityPage', answer, lang, path: '/events' });
  return { ...h, requests };
}

const selects = (tree) => all(tree, (node) => node.props['data-select'] !== undefined);
const rangeLabel = (tree) => textOf(tree).match(/(\d+)–(\d+) \/ (\d+)/)?.slice(1).map(Number);

test('ranking pages use common labels and request bounded server pages in both languages', () => {
  for (const lang of ['zh', 'en']) {
    const h = harness({ lang });
    let tree = h.render();
    assert.deepEqual(h.requests.at(-1), { teamId: undefined, projectId: undefined, offset: 0, limit: PAGE });
    assert.deepEqual(rangeLabel(tree), [1, 20, 45]);
    assert.equal(control(tree, h.t.common.previous).props.disabled, true);
    assert.equal(control(tree, h.t.common.next).props.disabled, false);
    control(tree, h.t.common.next).props.onClick();
    control(h.render(), h.t.common.next).props.onClick();
    tree = h.render();
    assert.equal(h.requests.at(-1).offset, 40);
    assert.deepEqual(rangeLabel(tree), [41, 45, 45]);
    assert.equal(control(tree, h.t.common.next).props.disabled, true);
    control(tree, h.t.common.previous).props.onClick();
    h.render();
    assert.equal(h.requests.at(-1).offset, 20);
  }
});

test('changing the project or team filter returns the ranking to its first page', () => {
  const h = harness();
  let tree = h.render();
  control(tree, h.t.common.next).props.onClick();
  tree = h.render();
  assert.equal(h.requests.at(-1).offset, 20);
  selects(tree)[0].props.onValueChange('project-two');
  tree = h.render();
  assert.deepEqual(h.requests.at(-1), { teamId: undefined, projectId: 'project-two', offset: 0, limit: PAGE });
  assert.deepEqual(rangeLabel(tree), [1, 20, 45]);
  control(tree, h.t.common.next).props.onClick();
  tree = h.render();
  assert.equal(h.requests.at(-1).offset, 20);
  // The team list is read once its picker opens; a team picked from it narrows the ranking.
  assert.ok(!h.queries.some((query) => query.queryKey[0] === 'team-names' && query.enabled !== false));
  selects(tree)[1].props.onOpenChange(true);
  tree = h.render();
  selects(tree)[1].props.onValueChange('team-two');
  tree = h.render();
  assert.deepEqual(h.requests.at(-1), { teamId: 'team-two', projectId: 'project-two', offset: 0, limit: PAGE });
  assert.equal(control(tree, h.t.common.previous).props.disabled, true);
});

test('a poll that removes the current last page returns to the nearest existing page', () => {
  let total = 45;
  const h = harness({ totals: () => total });
  const tree = h.render();
  control(tree, h.t.common.next).props.onClick();
  control(h.render(), h.t.common.next).props.onClick();
  h.render();
  assert.equal(h.requests.at(-1).offset, 40);
  // Five agents leave the scope: page 41-45 no longer exists.
  total = 40;
  h.render();
  let shown = h.render();
  assert.equal(h.requests.at(-1).offset, 20);
  assert.deepEqual(rangeLabel(shown), [21, 40, 40]);
  assert.equal(control(shown, h.t.common.next).props.disabled, true);
  // Everything leaves: back to the first page, which says there is no agent activity.
  total = 0;
  h.render();
  shown = h.render();
  assert.equal(h.requests.at(-1).offset, 0);
  assert.equal(rangeLabel(shown), undefined);
  assert.ok(textOf(shown).includes(h.t.analytics.noAgentData));
});
