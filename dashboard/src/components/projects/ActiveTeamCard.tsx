import { useMemo, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { Bot, ChevronDown, ChevronRight, Clock, History, MessageSquare, Play, Trash2, UserPlus, Users } from 'lucide-react';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Button } from '@/components/ui/button';
import { Skeleton } from '@/components/ui/skeleton';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Textarea } from '@/components/ui/textarea';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { TaskWarnings } from '@/components/tasks/TaskWarnings';
import { useTaskWriteWarnings } from '@/components/tasks/useTaskWriteWarnings';
import { TeamDisplayName } from '@/components/teams/TeamDisplayName';
import { NodeBadge } from '@/components/sync/NodeBadge';
import { LiveIndicator } from '@/components/shared/LiveIndicator';
import { RelativeTime } from '@/components/shared/RelativeTime';
import { ContextWatermarkBar } from '@/components/shared/ContextWatermarkBar';
import { useToast } from '@/components/shared/useToast';
import { StatusBadge as WorkflowStatusBadge } from '@/pages/WorkflowsPage';
import { useDeleteAgent } from '@/api/agents';
import { useRunTask } from '@/api/tasks';
import { useCreateMeeting } from '@/api/meetings';
import { useTeamActivities } from '@/api/activities';
import { useAgentIntents } from '@/api/decisions';
import type { AgentIntent } from '@/api/decisions';
import type { SummaryLeader } from '@/api/projects';
import { mergeMembers, useLiveTeamAgents, useRecentMembers, type TeamOverviewAgent } from '@/api/teamOverview';
import { useWorkflow, useWorkflowAgents } from '@/api/workflows';
import type { WorkflowAgentState } from '@/api/workflows';
import { agentKindLabel, isFreshWorking, readableAgentName } from '@/lib/agentPresentation';
import { resolveWorkflowAgentStatus } from '@/lib/workflowAgentStatus';
import { serverTimeMs } from '@/lib/datetime';
import { useT } from '@/i18n';
import { EVERY_NODE } from '@/lib/nodes';
import type { Team } from '@/types';
import { DecisionTimeline } from './DecisionTimeline';
import { ActivityTable } from './TeamActivityTable';
import { AgentStatusBadge, TeamStatusBadge } from './statusBadges';
import { isSessionKind, SessionTeamDisplayName, teamSessionId, teamWfId } from './sessionTeam';

/* ── Active Team Section ── */

function getDept(name: string): string {
  const lower = name.toLowerCase();
  for (const prefix of ['eng-fe', 'eng-be', 'qa', 'frontend', 'backend', 'eng', 'rd', 'ops']) {
    if (lower.startsWith(prefix + '-') || lower === prefix) return prefix;
  }
  return 'other';
}

/** 成员 + 经 workflow 观测层修正后的有效状态（一次算好，分流与渲染共用） */
type MemberView = { agent: TeamOverviewAgent; status: string };

/** 排序用的最后活跃时刻：无活跃记录退化到创建时间，仍不可解析记为 0（排到最后） */
function lastActiveMs(agent: TeamOverviewAgent): number {
  const ms = serverTimeMs(agent.last_active_at ?? agent.created_at);
  return Number.isNaN(ms) ? 0 : ms;
}

interface MemberCardProps {
  agent: TeamOverviewAgent;
  /** 有效状态（resolveWorkflowAgentStatus 的结果），决定徽章与高亮 */
  status: string;
  /** workflow 队成员的阶段标签：有则作主名，agent.name 降级为小字 */
  wfLabel?: string;
  intent?: AgentIntent;
  onDelete: () => void;
}

function MemberCard({ agent, status, wfLabel, intent, onDelete }: MemberCardProps) {
  const t = useT();
  const isBusy = status === 'busy';
  return (
    <div
      className={`relative rounded-lg border p-3 transition-colors ${
        isBusy
          ? 'border-l-4 border-l-green-500 bg-green-50/30 dark:bg-green-950/10'
          : 'border-l-4 border-l-gray-300 dark:border-l-gray-600'
      }`}
    >
      <div className="flex items-start justify-between">
        <div className="flex items-center gap-2 min-w-0">
          <Bot className={`h-4 w-4 flex-shrink-0 ${isBusy ? 'text-green-600' : 'text-muted-foreground'}`} />
          {wfLabel && agent.harness !== 'codex' ? (
            <span className="flex flex-col min-w-0 leading-tight">
              <span className="font-medium text-sm truncate">{wfLabel}</span>
              <span className="font-mono text-[10px] text-muted-foreground/50 truncate">
                {agent.name}
              </span>
            </span>
          ) : (
            <span className="font-medium text-sm truncate">
              {readableAgentName(agent, t.agentLive.sessionLeader, t.agentLive.unnamedAgent)}
            </span>
          )}
        </div>
        <div className="flex items-center gap-1 flex-shrink-0">
          <AgentStatusBadge status={status} context="member" />
          {isBusy && <LiveIndicator />}
          <Button
            size="icon"
            variant="ghost"
            className="h-6 w-6"
            aria-label={`${t.common.delete} ${agent.name}`}
            onClick={onDelete}
          >
            <Trash2 className="h-3 w-3" />
          </Button>
        </div>
      </div>
      <div className="mt-2 space-y-1 text-xs text-muted-foreground">
        <p>{agentKindLabel(agent, t.agentLive.harnessUnknown)}</p>
        <p><span className="text-muted-foreground/70">{t.projectDetail.agentRole}</span> {agent.role}</p>
        {wfLabel && agent.harness === 'codex' && (
          <p><span className="text-muted-foreground/70">{t.agentLive.roleTemplate}:</span> {wfLabel}</p>
        )}
        <p className="truncate">
          <span className="text-muted-foreground/70">{t.projectDetail.agentTask}</span>{' '}
          {agent.current_task || <span className="italic">{t.projectDetail.agentPending}</span>}
        </p>
        {isBusy && intent?.tool_name && (
          <div className="mt-1 rounded bg-green-50/50 dark:bg-green-950/20 px-1.5 py-1 space-y-0.5">
            <p className="font-medium text-green-700 dark:text-green-400 truncate">
              {intent.intent_summary}
            </p>
            {intent.input_preview && (
              <p className="truncate text-muted-foreground/80" title={intent.input_preview}>
                {intent.input_preview}
              </p>
            )}
          </div>
        )}
        <div className="flex items-center gap-1">
          <Clock className="h-3 w-3 text-muted-foreground/50" />
          {agent.last_active_at ? (
            <RelativeTime date={agent.last_active_at} />
          ) : (
            <span className="italic">{t.projectDetail.agentNoActivity}</span>
          )}
        </div>
        <ContextWatermarkBar watermark={agent} />
      </div>
    </div>
  );
}

export function ActiveTeamCard({
  team,
  sessions,
}: {
  team: Team;
  sessions?: SummaryLeader[] | null;
}) {
  const t = useT();
  const [historyOpen, setHistoryOpen] = useState(false);
  const [meetingOpen, setMeetingOpen] = useState(false);

  // workflow 团队：成员主名用观测层阶段标签，wf-<ccid> 降级小字
  //（与 CompletedTeamRow 同规则——此前活跃团队区漏接，用户 2026-07-07 实测指出）
  const wfId = teamWfId(team);
  const { data: run } = useWorkflow(wfId ?? '');
  const { data: wfAgents } = useWorkflowAgents(wfId ?? '', true);

  // All the project's cards share one answer with the working members; the others are only
  // counted. A card that shows them asks for its team's latest; so does a workflow team's,
  // whose own record can say that a member the agents table calls offline still works.
  const projectId = team.project_id ?? undefined;
  const { data: live, isLoading, dataUpdatedAt: agentsUpdatedAt } = useLiveTeamAgents(EVERY_NODE, projectId);
  const { data: recentMembers, isLoading: recentLoading } = useRecentMembers(
    EVERY_NODE, { projectId, teamId: team.id }, historyOpen || meetingOpen || !!wfId,
  );
  const liveTeam = live?.data.find(({ id }) => id === team.id);
  const agents = mergeMembers(liveTeam?.agents ?? [], recentMembers).filter((a) => a.role !== 'leader');
  const memberCount = liveTeam && liveTeam.agent_count - liveTeam.leader_count;
  const observedNow = useMemo(() => Date.now(), [agentsUpdatedAt]);
  const { data: activities, isLoading: activitiesLoading } = useTeamActivities(team.id);
  const { data: intentsData } = useAgentIntents(team.id);
  const intentMap = useMemo(() => {
    const map = new Map<string, AgentIntent>();
    for (const intent of (intentsData?.data ?? [])) {
      map.set(intent.agent_id, intent);
    }
    return map;
  }, [intentsData]);
  const navigate = useNavigate();
  const deleteAgent = useDeleteAgent();
  const runTask = useRunTask();
  const createMeeting = useCreateMeeting();
  const { showToast, toastNode } = useToast();
  const { warningNotice, recordWarnings, dismissWarnings } = useTaskWriteWarnings();

  const isSession = isSessionKind(team);
  const sessionId = isSession ? teamSessionId(team, sessions) : undefined;
  const labelByCc = useMemo(() => {
    const m: Record<string, { label: string; state?: WorkflowAgentState }> = {};
    for (const wa of wfAgents ?? []) {
      if (wa.cc_agent_id) m[wa.cc_agent_id] = { label: wa.label, state: wa.state };
    }
    return m;
  }, [wfAgents]);

  // 有效状态一次算好，分流与渲染共用（workflow 观测层 state 优先于 agents.status）
  const members = useMemo<MemberView[]>(
    () =>
      agents.map((agent) => ({
        agent,
        status: resolveWorkflowAgentStatus(
          agent,
          agent.cc_tool_use_id ? labelByCc[agent.cc_tool_use_id]?.state : undefined,
        ),
      })),
    [agents, labelByCc],
  );
  const busyAgentCount = useMemo(
    () => members.filter((m) => isFreshWorking({ ...m.agent, status: m.status }, observedNow)).length,
    [members, observedNow],
  );

  /* 在场成员平铺、已收工成员折叠（用户 2026-08-04 实测）：session 容器队 44 人里
     40 人 offline 全量平铺 + 红徽章，被误读成"历史成员没退出"。offline 是正常终态，
     agents 行又刻意禁删（审计留痕 + token 归因），所以折叠只能做在展示层。 */
  const activeMembers = useMemo(() => {
    const priority: Record<string, number> = { busy: 0, waiting: 1 };
    return members
      .filter((m) => isFreshWorking({ ...m.agent, status: m.status }, observedNow))
      .sort((a, b) => (priority[a.status] ?? 99) - (priority[b.status] ?? 99));
  }, [members, observedNow]);
  const historyMembers = useMemo(
    () =>
      members
        .filter((m) => !isFreshWorking({ ...m.agent, status: m.status }, observedNow))
        .sort((a, b) => lastActiveMs(b.agent) - lastActiveMs(a.agent)),
    [members, observedNow],
  );

  const historyCount = (memberCount ?? 0) - activeMembers.length;

  const DEPT_LABELS: Record<string, string> = {
    qa: t.projectDetail.deptQA,
    frontend: t.projectDetail.deptFrontend,
    backend: t.projectDetail.deptBackend,
    'eng-fe': t.projectDetail.deptFrontend,
    'eng-be': t.projectDetail.deptBackend,
    eng: t.projectDetail.deptEng,
    rd: t.projectDetail.deptRD,
    ops: t.projectDetail.deptOps,
    other: t.projectDetail.deptOther,
  };

  const deptGroups = useMemo(() => {
    const groups = new Map<string, MemberView[]>();
    for (const member of activeMembers) {
      const dept = getDept(member.agent.name);
      if (!groups.has(dept)) groups.set(dept, []);
      groups.get(dept)!.push(member);
    }
    return groups;
  }, [activeMembers]);

  const [deleteTarget, setDeleteTarget] = useState<{ id: string; name: string } | null>(null);
  const [taskOpen, setTaskOpen] = useState(false);
  const [taskTitle, setTaskTitle] = useState('');
  const [taskDesc, setTaskDesc] = useState('');
  const [meetingTopic, setMeetingTopic] = useState('');

  return (
    <Card>
      {toastNode}
      <TaskWarnings notice={warningNotice} onDismiss={dismissWarnings} />
      <CardHeader>
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-3 min-w-0">
            <Users className="h-5 w-5 text-blue-600 shrink-0" />
            <CardTitle className="text-base">
              {isSession ? (
                <SessionTeamDisplayName team={team} sessions={sessions} />
              ) : (
                <TeamDisplayName team={team} />
              )}
            </CardTitle>
            <NodeBadge origin={team.origin_node} />
            {run ? <WorkflowStatusBadge status={run.status} /> : <TeamStatusBadge status={team.status} />}
            <span className="text-sm text-muted-foreground whitespace-nowrap">
              {memberCount !== undefined && (isSession
                ? t.projectDetail.memberCountSession(busyAgentCount, memberCount)
                : t.projectDetail.memberCount(memberCount))}
            </span>
            {run && (
              <Link
                to={`/workflows/${run.wf_id}`}
                className="text-xs text-primary hover:underline whitespace-nowrap"
              >
                {t.projectDetail.viewSwimlane}
              </Link>
            )}
            {sessionId && (
              <Link to={`/sessions/${sessionId}`} className="text-xs text-primary hover:underline whitespace-nowrap">
                {t.projectDetail.viewSwimlane}
              </Link>
            )}
          </div>
          <div className="flex gap-2">
            <Button size="sm" variant="outline" onClick={() => { runTask.reset(); setTaskOpen(true); }}>
              <Play className="mr-1 h-3 w-3" /> {t.projectDetail.runTask}
            </Button>
            <Button size="sm" variant="outline" onClick={() => setMeetingOpen(true)}>
              <MessageSquare className="mr-1 h-3 w-3" /> {t.projectDetail.startMeeting}
            </Button>
          </div>
        </div>
        {run?.summary && (
          <p className="text-xs text-muted-foreground mt-1 line-clamp-2">{run.summary}</p>
        )}
      </CardHeader>
      <CardContent>
        {isLoading ? (
          <Skeleton className="h-20 w-full" />
        ) : memberCount === undefined ? (
          <p className="py-8 text-center text-sm text-muted-foreground">{t.common.notLoaded}</p>
        ) : memberCount === 0 ? (
          <div className="flex flex-col items-center gap-3 py-8">
            <UserPlus className="h-8 w-8 text-muted-foreground/40" />
            <div className="text-center">
              <p className="text-sm font-medium text-muted-foreground">{t.projectDetail.noMembers}</p>
              <p className="text-xs text-muted-foreground/70 mt-1">{t.projectDetail.noMembersHint}</p>
            </div>
          </div>
        ) : (
          <div className="space-y-5">
            {Array.from(deptGroups.entries()).map(([dept, deptMembers]) => (
              <div key={dept}>
                {deptGroups.size > 1 && (
                  <p className="text-xs font-semibold text-muted-foreground uppercase tracking-wide mb-2">
                    {DEPT_LABELS[dept] ?? dept}
                    <span className="ml-1 font-normal normal-case">({deptMembers.length})</span>
                  </p>
                )}
                <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
                  {deptMembers.map(({ agent, status }) => (
                    <MemberCard
                      key={agent.id}
                      agent={agent}
                      status={status}
                      wfLabel={agent.cc_tool_use_id ? labelByCc[agent.cc_tool_use_id]?.label : undefined}
                      intent={intentMap.get(agent.id)}
                      onDelete={() => setDeleteTarget({ id: agent.id, name: agent.name })}
                    />
                  ))}
                </div>
              </div>
            ))}

            {/* 历史成员：默认折叠成一行计数，点开才铺开完整列表 */}
            {historyCount > 0 && (
              <div className={deptGroups.size > 0 ? 'border-t pt-3' : ''}>
                <button
                  type="button"
                  onClick={() => setHistoryOpen((v) => !v)}
                  aria-expanded={historyOpen}
                  className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-xs text-muted-foreground transition-colors hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                >
                  {historyOpen ? (
                    <ChevronDown className="h-3.5 w-3.5 shrink-0" />
                  ) : (
                    <ChevronRight className="h-3.5 w-3.5 shrink-0" />
                  )}
                  <History className="h-3.5 w-3.5 shrink-0" />
                  <span className="font-medium tabular-nums">
                    {t.projectDetail.historyMembers(historyCount)}
                  </span>
                  <span className="truncate text-muted-foreground/70">
                    {t.projectDetail.historyMembersHint}
                  </span>
                </button>
                {historyOpen && (
                  <div className="mt-3 grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
                    {historyMembers.map(({ agent, status }) => (
                      <MemberCard
                        key={agent.id}
                        agent={agent}
                        status={status}
                        wfLabel={agent.cc_tool_use_id ? labelByCc[agent.cc_tool_use_id]?.label : undefined}
                        onDelete={() => setDeleteTarget({ id: agent.id, name: agent.name })}
                      />
                    ))}
                    {!recentLoading && historyCount > historyMembers.length && (
                      <p className="p-3 text-xs text-muted-foreground">
                        {t.common.membersNotListed(historyCount - historyMembers.length)}
                      </p>
                    )}
                  </div>
                )}
              </div>
            )}
          </div>
        )}

        {/* Activity tracking table */}
        <ActivityTable activities={activities?.data} loading={activitiesLoading} t={t} />

        {/* Decision timeline */}
        <DecisionTimeline teamId={team.id} />
      </CardContent>

      {/* Delete Agent Dialog */}
      <Dialog open={!!deleteTarget} onOpenChange={() => setDeleteTarget(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t.projectDetail.confirmDeleteAgent}</DialogTitle>
            <DialogDescription>{t.projectDetail.confirmDeleteAgentDesc(deleteTarget?.name ?? '')}</DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setDeleteTarget(null)}>{t.common.cancel}</Button>
            <Button variant="destructive" disabled={deleteAgent.isPending} onClick={() => {
              if (deleteTarget) deleteAgent.mutate({ id: deleteTarget.id, team_id: team.id }, { onSuccess: () => setDeleteTarget(null) });
            }}>{deleteAgent.isPending ? t.common.deleting : t.common.confirm_delete}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Run Task Dialog */}
      <Dialog open={taskOpen} onOpenChange={setTaskOpen}>
        <DialogContent>
          <form onSubmit={(e) => {
            e.preventDefault();
            if (!taskTitle.trim()) return;
            runTask.mutate(
              { team_id: team.id, title: taskTitle.trim(), description: taskDesc.trim() },
              {
                onSuccess: (res) => {
                  setTaskOpen(false);
                  setTaskTitle('');
                  setTaskDesc('');
                  recordWarnings(res);
                  showToast(res._hint ?? res.message);
                },
              },
            );
          }}>
            <DialogHeader>
              <DialogTitle>{t.projectDetail.createTask}</DialogTitle>
              <DialogDescription>{t.projectDetail.runTaskHint}</DialogDescription>
            </DialogHeader>
            <div className="grid gap-4 py-4">
              <div className="grid gap-2">
                <Label>{t.projectDetail.taskTitleLabel}</Label>
                <Input value={taskTitle} onChange={(e) => setTaskTitle(e.target.value)} required />
              </div>
              <div className="grid gap-2">
                <Label>{t.projectDetail.taskDescLabel}</Label>
                <Textarea value={taskDesc} onChange={(e) => setTaskDesc(e.target.value)} />
              </div>
              {runTask.isError && (
                <p role="alert" className="text-sm text-destructive">{t.common.submitFailed(runTask.error.message)}</p>
              )}
            </div>
            <DialogFooter>
              <Button type="submit" disabled={runTask.isPending}>
                {runTask.isPending ? t.common.creating : t.common.create}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>

      {/* Meeting Dialog */}
      <Dialog open={meetingOpen} onOpenChange={setMeetingOpen}>
        <DialogContent>
          <form onSubmit={(e) => {
            e.preventDefault();
            if (!meetingTopic.trim()) return;
            createMeeting.mutate(
              { team_id: team.id, topic: meetingTopic.trim(), participants: agents.map((a) => a.name) },
              { onSuccess: (data) => { setMeetingOpen(false); setMeetingTopic(''); if (data?.data?.id) navigate(`/meetings/${data.data.id}`); } },
            );
          }}>
            <DialogHeader>
              <DialogTitle>{t.projectDetail.startMeetingDialog}</DialogTitle>
              <DialogDescription>{t.projectDetail.meetingHint}</DialogDescription>
            </DialogHeader>
            <div className="grid gap-4 py-4">
              <div className="grid gap-2">
                <Label>{t.projectDetail.meetingTopicLabel}</Label>
                <Input value={meetingTopic} onChange={(e) => setMeetingTopic(e.target.value)} required />
              </div>
            </div>
            <DialogFooter>
              <Button type="submit" disabled={createMeeting.isPending || recentLoading}>
                {createMeeting.isPending ? t.common.creating : t.projectDetail.initiate}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
    </Card>
  );
}
