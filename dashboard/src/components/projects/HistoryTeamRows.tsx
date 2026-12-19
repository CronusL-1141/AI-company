import { useState } from 'react';
import { Link } from 'react-router-dom';
import { Bot, ChevronDown, ChevronRight, History } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { TeamDisplayName } from '@/components/teams/TeamDisplayName';
import { fmtDuration, StatusBadge as WorkflowStatusBadge } from '@/pages/WorkflowsPage';
import { useAgents } from '@/api/agents';
import type { SummaryLeader } from '@/api/projects';
import { useWorkflowAgents } from '@/api/workflows';
import type { WorkflowRun } from '@/api/workflows';
import { agentKindLabel, readableAgentName, readableMemberName } from '@/lib/agentPresentation';
import { formatDateTime } from '@/lib/datetime';
import { useT } from '@/i18n';
import type { Team } from '@/types';
import { useProjectSessionRuns } from '@/api/execution';
import type { SessionRunSummary } from '@/api/execution';
import { MiniActivityStrip } from '@/components/execution/MiniActivityStrip';
import { sessionSummaryText } from '@/components/execution/laneFormat';
import { TeamStatusBadge } from './statusBadges';
import { SessionTeamDisplayName, teamWfId } from './sessionTeam';
import { FoldBox } from '@/components/desk/Fold';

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
    <div className="border rounded-lg">
      <div className="w-full flex items-center gap-3 px-4 py-3 hover:bg-muted/50 transition-colors">
        <button
          className="flex flex-1 min-w-0 items-center gap-3 text-left"
          onClick={() => setExpanded(!expanded)}
        >
          {expanded ? <ChevronDown className="h-4 w-4 shrink-0" /> : <ChevronRight className="h-4 w-4 shrink-0" />}
          <span className="font-medium text-sm truncate">
            <TeamDisplayName team={team} />
          </span>
          {/* 方案 A（用户 2026-07-07 拍板）：workflow 团队行内摘要——run 状态/agent 数/耗时 */}
          {run ? <WorkflowStatusBadge status={run.status} /> : <TeamStatusBadge status={team.status} />}
          {run && (
            <span className="text-xs text-muted-foreground tabular-nums whitespace-nowrap">
              {run.agent_count} agents · {fmtDuration(run.duration_ms)}
            </span>
          )}
          {completedAt && (
            <span className="text-xs text-muted-foreground ml-auto whitespace-nowrap">
              {formatDateTime(completedAt, {
                month: '2-digit',
                day: '2-digit',
                hour: '2-digit',
                minute: '2-digit',
              })}
            </span>
          )}
        </button>
        {run && (
          <Link
            to={`/workflows/${run.wf_id}`}
            className="text-xs text-primary hover:underline whitespace-nowrap shrink-0"
          >
            {t.projectDetail.viewSwimlane}
          </Link>
        )}
      </div>
      {expanded && (
        <div className="px-4 pb-3 border-t">
          {team.summary && (
            <p className="text-sm text-muted-foreground py-2">{team.summary}</p>
          )}
          {agents.length > 0 && (
            <div className="text-xs text-muted-foreground space-y-1 pt-1">
              {agents.map((a) => (
                <div key={a.id} className="flex items-center gap-2">
                  <Bot className="h-3 w-3" />
                  <span>{readableMemberName(a, a.cc_tool_use_id ? labelByCc[a.cc_tool_use_id] : undefined, t.agentLive.sessionLeader, t.agentLive.unnamedAgent)}</span>
                  {a.harness !== 'codex' && a.cc_tool_use_id && labelByCc[a.cc_tool_use_id] && (
                    <span className="font-mono text-[10px] text-muted-foreground">
                      {a.name}
                    </span>
                  )}
                  <span className="text-muted-foreground">({a.role})</span>
                  <span>{agentKindLabel(a, t.agentLive.harnessUnknown)}</span>
                </div>
              ))}
            </div>
          )}
          {agents.length === 0 && !team.summary && (
            <p className="text-xs text-muted-foreground py-2">{t.projectDetail.noDetailRecord}</p>
          )}
        </div>
      )}
    </div>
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

  const fmt = (iso: string) =>
    formatDateTime(iso, {
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
    });
  const startLabel = fmt(summary?.started_at ?? team.created_at);
  const endLabel = summary?.last_active_at ? fmt(summary.last_active_at) : t.projectDetail.sessionTimeUnknownEnd;

  return (
    <div className="border rounded-lg">
      <div className="w-full flex items-center gap-3 px-4 py-3 hover:bg-muted/50 transition-colors">
        <button
          className="flex flex-1 min-w-0 items-center gap-3 text-left"
          onClick={() => setExpanded(!expanded)}
        >
          {expanded ? <ChevronDown className="h-4 w-4 shrink-0" /> : <ChevronRight className="h-4 w-4 shrink-0" />}
          <span className="font-medium text-sm truncate">
            <SessionTeamDisplayName team={team} sessions={sessions} title={summary?.title} />
          </span>
          <TeamStatusBadge status={team.status} />
          {summary && (
            <span className="text-xs text-muted-foreground whitespace-nowrap tabular-nums">{sessionSummaryText(t, summary)}</span>
          )}
          {summary && summary.strip.length > 0 && <MiniActivityStrip strip={summary.strip} buckets={summary.strip_buckets} />}
          <span className="text-xs text-muted-foreground ml-auto whitespace-nowrap tabular-nums"
            title={t.projectDetail.sessionTimeRangeHint}>
            {t.projectDetail.sessionTimeRange(startLabel, endLabel)}
          </span>
        </button>
        {summary?.session_id && (
          <Link to={`/sessions/${summary.session_id}`} className="text-xs text-primary hover:underline whitespace-nowrap shrink-0">
            {t.projectDetail.viewSwimlane}
          </Link>
        )}
      </div>
      {expanded && (
        <div className="px-4 pb-3 border-t">
          {team.summary && (
            <p className="text-sm text-muted-foreground py-2">{team.summary}</p>
          )}
          {agents.length > 0 && (
            <div className="text-xs text-muted-foreground space-y-1 pt-1">
              {agents.map((a) => (
                <div key={a.id} className="flex items-center gap-2">
                  <Bot className="h-3 w-3" />
                  <span>{readableAgentName(a, t.agentLive.sessionLeader, t.agentLive.unnamedAgent)}</span>
                  <span className="text-muted-foreground">({a.role})</span>
                  <span>{agentKindLabel(a, t.agentLive.harnessUnknown)}</span>
                </div>
              ))}
            </div>
          )}
          {agents.length === 0 && !team.summary && (
            <p className="text-xs text-muted-foreground py-2">{t.projectDetail.noDetailRecord}</p>
          )}
        </div>
      )}
    </div>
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
      <div className="d-fold-body space-y-3">
        <div className="flex flex-wrap items-center gap-2">
          <label className="ml-auto flex items-center gap-1.5 text-xs text-muted-foreground">
            <input type="checkbox" checked={onlyWithSubagents}
              onChange={(event) => { setOnlyWithSubagents(event.target.checked); setCursors([]); }} />
            {t.execution.onlyWithSubagents}
          </label>
        </div>
        {error && <p role="alert" className="text-xs text-muted-foreground">{t.execution.loadFailed}</p>}
        {page && !page.complete && <p role="alert" className="text-xs text-warning-ink">{t.execution.historyIncomplete}</p>}
        <div className="space-y-2">
          {items.map((item) =>
            item.kind === 'session' ? (
              <CompletedSessionRow key={item.team.id} team={item.team} sessions={sessions} summary={item.session} />
            ) : (
              <CompletedTeamRow key={item.team.id} team={item.team} run={item.run ?? undefined} />
            ),
          )}
        </div>
        {(cursors.length > 0 || page?.next_cursor) && (
          <div className="flex items-center justify-end gap-2">
            <Button size="sm" variant="outline" disabled={cursors.length === 0}
              onClick={() => setCursors(cursors.slice(0, -1))}>{t.execution.prevPage}</Button>
            <span className="text-xs tabular-nums text-muted-foreground">{cursors.length + 1}</span>
            <Button size="sm" variant="outline" disabled={!page?.next_cursor}
              onClick={() => page?.next_cursor && setCursors([...cursors, page.next_cursor])}>{t.execution.nextPage}</Button>
          </div>
        )}
      </div>
    </FoldBox>
  );
}
