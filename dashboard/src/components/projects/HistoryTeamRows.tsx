import { useState } from 'react';
import { Link } from 'react-router-dom';
import { ChevronRight, History } from 'lucide-react';
import { TeamDisplayName } from '@/components/teams/TeamDisplayName';
import { fmtDuration, RunStatusBadge as WorkflowStatusBadge } from '@/components/workflows/RunStatus';
import { useAgents } from '@/api/agents';
import type { SummaryLeader } from '@/api/projects';
import { useWorkflowAgents } from '@/api/workflows';
import type { WorkflowRun } from '@/api/workflows';
import { agentKindLabel, readableAgentName, readableMemberName } from '@/lib/agentPresentation';
import { formatDateTime } from '@/lib/datetime';
import { useT } from '@/i18n';
import type { Agent, Team } from '@/types';
import { useProjectSessionRuns } from '@/api/execution';
import type { SessionRunSummary } from '@/api/execution';
import { MiniActivityStrip } from '@/components/execution/MiniActivityStrip';
import { sessionSummaryText } from '@/components/execution/laneFormat';
import { TeamStatusBadge } from './statusBadges';
import { SessionTeamDisplayName, teamWfId } from './sessionTeam';
import { FoldBox } from '@/components/desk/Fold';

/** A finished team's time: month, day and minute. */
const SHORT: Intl.DateTimeFormatOptions = { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' };

/**
 * What a finished team did and who was in it, under its row once opened: each member by name (with
 * its own id beside a run's label for it), role and kind.
 */
function FinishedTeamBody({ summary, members }: {
  summary?: string | null;
  members: Array<{ agent: Agent; name: string; own?: string }>;
}) {
  const t = useT();
  return (
    <div className="d-hist-body">
      {summary && <p>{summary}</p>}
      {members.map(({ agent, name, own }) => (
        <p key={agent.id} className="d-meta">
          <span className="text-foreground">{name}</span>
          {own && <span className="font-mono">{own}</span>}
          <span>{t.projectDetail.agentRole} {agent.role}</span>
          <span>{agentKindLabel(agent, t.agentLive.harnessUnknown)}</span>
        </p>
      ))}
      {members.length === 0 && !summary && <p>{t.projectDetail.noDetailRecord}</p>}
    </div>
  );
}

/* ── Completed Team Row (collapsible) ── */

export function CompletedTeamRow({ team, run }: { team: Team; run?: WorkflowRun }) {
  const t = useT();
  const [expanded, setExpanded] = useState(false);
  const { data: agentsData } = useAgents(expanded ? team.id : '');
  const agents = (agentsData?.data ?? []).filter((a) => a.role !== 'leader');

  // workflow 团队：成员主名用观测层阶段标签（cc_tool_use_id↔cc_agent_id 关联），
  // wf-<ccid> 降级小字（用户 2026-07-06 需求）。
  const wfId = teamWfId(team);
  const { data: wfAgents } = useWorkflowAgents(expanded && wfId ? wfId : '');
  const labelByCc: Record<string, string> = {};
  for (const wa of wfAgents ?? []) {
    if (wa.cc_agent_id) labelByCc[wa.cc_agent_id] = wa.label;
  }

  const completedAt = run?.completed_at ?? team.completed_at;
  return (
    <li>
      <div className="d-hist-line">
        <button type="button" className="d-row d-hist-row" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
          <span className="d-what">
            <ChevronRight className="d-ic" aria-hidden="true" />
            <strong className="cut"><TeamDisplayName team={team} /></strong>
            {/* 方案 A（用户 2026-07-07 拍板）：workflow 团队行内摘要——run 状态/agent 数/耗时 */}
            {run ? <WorkflowStatusBadge status={run.status} /> : <TeamStatusBadge status={team.status} />}
            {run && <span className="lead num">{t.projectDetail.agentsCount(run.agent_count)} · {fmtDuration(run.duration_ms)}</span>}
          </span>
          {completedAt && <span className="lead end num">{formatDateTime(completedAt, SHORT)}</span>}
        </button>
        {run && <Link to={`/workflows/${run.wf_id}`} className="d-btn">{t.projectDetail.viewSwimlane}</Link>}
      </div>
      {expanded && (
        <FinishedTeamBody summary={team.summary} members={agents.map((agent) => {
          const label = agent.cc_tool_use_id ? labelByCc[agent.cc_tool_use_id] : undefined;
          return { agent, name: readableMemberName(agent, label, t.agentLive.sessionLeader, t.agentLive.unnamedAgent),
            own: agent.harness !== 'codex' && label ? agent.name : undefined };
        })} />
      )}
    </li>
  );
}

/** kind=session 容器队完成态专属行：会话摘要（子 agent 数、活跃时长、用量、活动条）、
 *  「起始 → 最后活动」与「查看泳道 →」（docs/subagent-execution-lanes-design.md §6.3）。
 *  最后活动由成员的最后活动在读取时推出，不是结束时间；会话可以被恢复。
 *  Leader 与子 agent 的用量分列不相加，只显示 output 层。 */
export function CompletedSessionRow({
  team,
  sessions,
  summary,
}: {
  team: Team;
  sessions?: SummaryLeader[] | null;
  summary?: SessionRunSummary | null;
}) {
  const t = useT();
  const [expanded, setExpanded] = useState(false);
  const { data: agentsData } = useAgents(expanded ? team.id : '');
  const agents = (agentsData?.data ?? []).filter((a) => a.role !== 'leader');

  const startLabel = formatDateTime(summary?.started_at ?? team.created_at, SHORT);
  const endLabel = summary?.last_active_at ? formatDateTime(summary.last_active_at, SHORT) : t.projectDetail.sessionTimeUnknownEnd;

  return (
    <li>
      <div className="d-hist-line">
        <button type="button" className="d-row d-hist-row" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
          <span className="d-what">
            <ChevronRight className="d-ic" aria-hidden="true" />
            <strong className="cut"><SessionTeamDisplayName team={team} sessions={sessions} title={summary?.title} /></strong>
            <TeamStatusBadge status={team.status} />
            {summary && <span className="lead num">{sessionSummaryText(t, summary)}</span>}
            {summary && summary.strip.length > 0 && <MiniActivityStrip strip={summary.strip} buckets={summary.strip_buckets} />}
          </span>
          <span className="lead end num" title={t.projectDetail.sessionTimeRangeHint}>{t.projectDetail.sessionTimeRange(startLabel, endLabel)}</span>
        </button>
        {summary?.session_id && <Link to={`/sessions/${summary.session_id}`} className="d-btn">{t.projectDetail.viewSwimlane}</Link>}
      </div>
      {expanded && (
        <FinishedTeamBody summary={team.summary} members={agents.map((agent) => (
          { agent, name: readableAgentName(agent, t.agentLive.sessionLeader, t.agentLive.unnamedAgent) }))} />
      )}
    </li>
  );
}

/** The project's finished teams, newest first, 20 a page (GET /api/projects/{id}/session-runs).
 *  Sessions without subagents stay in the list (the Leader's own work is work too);
 *  the filter hides them on request. */
export function ProjectHistory({ projectId, sessions }: { projectId: string; sessions?: SummaryLeader[] | null }) {
  const t = useT();
  const [onlyWithSubagents, setOnlyWithSubagents] = useState(false);
  const [cursors, setCursors] = useState<string[]>([]);
  const cursor = cursors[cursors.length - 1];
  const { data: page, error } = useProjectSessionRuns(projectId, cursor, onlyWithSubagents);
  const items = page?.items ?? [];
  if (!error && page && page.total === 0 && !onlyWithSubagents) return null;
  return (
    <FoldBox section="history-teams" label={<>
      <History className="h-4 w-4" aria-hidden="true" />
      <span className="num">{t.projectDetail.historyTeamsTitle(page?.total ?? '—')}</span>
    </>}>
      <div className="d-fold-body grid gap-3">
        <div className="d-bar">
          <label className="end flex items-center gap-1.5 text-xs text-muted-foreground">
            <input type="checkbox" checked={onlyWithSubagents}
              onChange={(event) => { setOnlyWithSubagents(event.target.checked); setCursors([]); }} />
            {t.execution.onlyWithSubagents}
          </label>
        </div>
        {error && <p role="alert" className="d-none">{t.execution.loadFailed}</p>}
        {page && !page.complete && <p role="alert" className="d-none warn">{t.execution.historyIncomplete}</p>}
        <ul className="d-rows">
          {items.map((item) =>
            item.kind === 'session' ? (
              <CompletedSessionRow key={item.team.id} team={item.team} sessions={sessions} summary={item.session} />
            ) : (
              <CompletedTeamRow key={item.team.id} team={item.team} run={item.run ?? undefined} />
            ),
          )}
        </ul>
        {(cursors.length > 0 || page?.next_cursor) && (
          <div className="d-bar">
            <button type="button" className="d-btn end" disabled={cursors.length === 0}
              onClick={() => setCursors(cursors.slice(0, -1))}>{t.execution.prevPage}</button>
            <span className="sub num">{cursors.length + 1}</span>
            <button type="button" className="d-btn" disabled={!page?.next_cursor}
              onClick={() => page?.next_cursor && setCursors([...cursors, page.next_cursor])}>{t.execution.nextPage}</button>
          </div>
        )}
      </div>
    </FoldBox>
  );
}
