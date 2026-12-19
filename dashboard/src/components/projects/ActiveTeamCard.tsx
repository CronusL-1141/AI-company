import { useMemo, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { Clock, MessageSquare, Play, UserPlus, Users } from 'lucide-react';
import { Bot as BotIcon, hostClass } from '@/components/desk/Bot';
import { Button } from '@/components/ui/button';
import { Skeleton } from '@/components/ui/skeleton';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Textarea } from '@/components/ui/textarea';
import {
  Dialog,
  DialogContent,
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
import { useRunTask } from '@/api/tasks';
import { useCreateMeeting } from '@/api/meetings';
import { useTeamActivities } from '@/api/activities';
import { useAgentIntents } from '@/api/decisions';
import type { AgentIntent } from '@/api/decisions';
import type { SummaryLeader, SummarySession } from '@/api/projects';
import { mergeMembers, useLiveTeamAgents, useRecentMembers, type TeamOverviewAgent } from '@/api/teamOverview';
import { useWorkflow, useWorkflowAgents } from '@/api/workflows';
import type { WorkflowAgentState } from '@/api/workflows';
import { agentKindLabel, isFreshWorking, readableAgentName, sessionName } from '@/lib/agentPresentation';
import { cn } from '@/lib/utils';
import { resolveWorkflowAgentStatus } from '@/lib/workflowAgentStatus';
import { serverTimeMs } from '@/lib/datetime';
import { useT } from '@/i18n';
import { EVERY_NODE } from '@/lib/nodes';
import type { Team } from '@/types';
import { DecisionTimeline } from './DecisionTimeline';
import { ActivityTable } from './TeamActivityTable';
import { AgentStatusBadge, TeamStatusBadge } from './statusBadges';
import { SessionFacts, SessionHead } from './SessionCard';
import { isSessionKind, SessionTeamDisplayName, teamSessionId, teamWfId } from './sessionTeam';
import { FoldToggle } from '@/components/desk/Fold';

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
}

/** One member: who, on what, what it is doing this minute, when it last moved. Members are never deleted here. */
function MemberCard({ agent, status, wfLabel, intent }: MemberCardProps) {
  const t = useT();
  const isBusy = status === 'busy';
  return (
    <div className={cn('d-member', isBusy && 'busy')}>
      <div className="top">
        <BotIcon harness={agent.harness} mood={isBusy ? 'open' : 'shut'} />
        {wfLabel && agent.harness !== 'codex' ? (
          <span className="name">
            <strong className="cut">{wfLabel}</strong>
            <small className="cut font-mono">{agent.name}</small>
          </span>
        ) : (
          <span className="name"><strong className="cut">{readableAgentName(agent, t.agentLive.sessionLeader, t.agentLive.unnamedAgent)}</strong></span>
        )}
        <AgentStatusBadge status={status} context="member" />
        {isBusy && <LiveIndicator />}
      </div>
      <p className="sub">
        {agentKindLabel(agent, t.agentLive.harnessUnknown)} · {t.projectDetail.agentRole} {agent.role}
        {wfLabel && agent.harness === 'codex' && <> · {t.agentLive.roleTemplate}: {wfLabel}</>}
      </p>
      <p className="sub cut">
        {t.projectDetail.agentTask} {agent.current_task || <span className="italic">{t.projectDetail.agentPending}</span>}
      </p>
      {isBusy && intent?.tool_name && (
        <div className="intent">
          <p className="cut">{intent.intent_summary}</p>
          {intent.input_preview && <p className="cut sub" title={intent.input_preview}>{intent.input_preview}</p>}
        </div>
      )}
      <p className="sub flex items-center gap-1">
        <Clock className="h-3 w-3" />
        {agent.last_active_at ? <RelativeTime date={agent.last_active_at} /> : <span className="italic">{t.projectDetail.agentNoActivity}</span>}
      </p>
      <ContextWatermarkBar watermark={agent} />
    </div>
  );
}

/**
 * A team at work in the project: its members (the finished ones folded), what it can be given
 * (a task, a meeting), and its activity and decisions, folded until asked for. A session's own
 * team carries that session's head and facts, so the session is one card, not two.
 */
export function ActiveTeamCard({
  team,
  sessions,
  session,
}: {
  team: Team;
  sessions?: SummaryLeader[] | null;
  session?: SummarySession;
}) {
  const t = useT();
  const [historyOpen, setHistoryOpen] = useState(false);
  const [meetingOpen, setMeetingOpen] = useState(false);
  const [logOpen, setLogOpen] = useState<'activity' | 'decisions' | null>(null);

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
  // Read only while shown: the table and the timeline are folded at first.
  const { data: activities, isLoading: activitiesLoading } = useTeamActivities(logOpen === 'activity' ? team.id : '');
  const { data: intentsData } = useAgentIntents(team.id);
  const intentMap = useMemo(() => {
    const map = new Map<string, AgentIntent>();
    for (const intent of (intentsData?.data ?? [])) {
      map.set(intent.agent_id, intent);
    }
    return map;
  }, [intentsData]);
  const navigate = useNavigate();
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

  const [taskOpen, setTaskOpen] = useState(false);
  const [taskTitle, setTaskTitle] = useState('');
  const [taskDesc, setTaskDesc] = useState('');
  const [meetingTopic, setMeetingTopic] = useState('');

  const swimlane = run ? `/workflows/${run.wf_id}` : sessionId ? `/sessions/${sessionId}` : null;
  const renderMembers = (list: MemberView[], withIntent: boolean) => list.map(({ agent, status }) => (
    <MemberCard
      key={agent.id}
      agent={agent}
      status={status}
      wfLabel={agent.cc_tool_use_id ? labelByCc[agent.cc_tool_use_id]?.label : undefined}
      intent={withIntent ? intentMap.get(agent.id) : undefined}
    />
  ));

  return (
    <article className={cn('d-team', session && `d-pane d-sess ${hostClass(session.harness)}`)}
      aria-label={session ? sessionName(session, t.agentLive.sessionLeader, t.agentLive.unnamedAgent) : team.name}>
      {toastNode}
      <TaskWarnings notice={warningNotice} onDismiss={dismissWarnings} />
      <header>
        {session ? <SessionHead session={session} /> : (
          <div className="d-team-name">
            <Users className="d-ic" aria-hidden="true" />
            <h3>{isSession ? <SessionTeamDisplayName team={team} sessions={sessions} /> : <TeamDisplayName team={team} />}</h3>
            <NodeBadge origin={team.origin_node} />
            {run ? <WorkflowStatusBadge status={run.status} /> : <TeamStatusBadge status={team.status} />}
          </div>
        )}
        <div className="acts">
          {swimlane && <Link className="d-btn" to={swimlane}>{t.projectDetail.viewSwimlane}</Link>}
          <button type="button" className="d-btn" onClick={() => { runTask.reset(); setTaskOpen(true); }}>
            <Play className="d-ic" aria-hidden="true" />{t.projectDetail.runTask}
          </button>
          <button type="button" className="d-btn" onClick={() => { createMeeting.reset(); setMeetingOpen(true); }}>
            <MessageSquare className="d-ic" aria-hidden="true" />{t.projectDetail.startMeeting}
          </button>
        </div>
      </header>
      {session && <SessionFacts session={session} />}
      {run?.summary && <p className="text-xs text-muted-foreground line-clamp-2">{run.summary}</p>}

      <section className="d-block" aria-label={t.projectDetail.members}>
        <h3>
          {t.projectDetail.members}
          {memberCount !== undefined && <span className="num"> {isSession
            ? t.projectDetail.memberCountSession(busyAgentCount, memberCount)
            : t.projectDetail.memberCount(memberCount)}</span>}
          {session && <span className="team-id font-mono" title={team.name}>{team.name}</span>}
        </h3>
        {isLoading ? (
          <Skeleton className="h-20 w-full" />
        ) : memberCount === undefined ? (
          <p className="d-none">{t.common.notLoaded}</p>
        ) : memberCount === 0 ? (
          <p className="d-none" title={t.projectDetail.noMembersHint}><UserPlus className="inline h-4 w-4 mr-1" />{t.projectDetail.noMembers}</p>
        ) : (
          <div className="grid gap-4">
            {Array.from(deptGroups.entries()).map(([dept, deptMembers]) => (
              <div key={dept} className="grid gap-2">
                {deptGroups.size > 1 && (
                  <h4 className="d-sub-head">{DEPT_LABELS[dept] ?? dept}<span className="num"> ({deptMembers.length})</span></h4>
                )}
                <div className="d-members">{renderMembers(deptMembers, true)}</div>
              </div>
            ))}

            {/* 历史成员：默认折叠成一行计数，点开才铺开完整列表 */}
            {historyCount > 0 && (
              <div className="grid gap-2">
                <FoldToggle open={historyOpen} onToggle={() => setHistoryOpen((v) => !v)} title={t.projectDetail.historyMembersHint}>
                  <span className="num">{t.projectDetail.historyMembers(historyCount)}</span>
                </FoldToggle>
                {historyOpen && (
                  <div className="d-members">
                    {renderMembers(historyMembers, false)}
                    {!recentLoading && historyCount > historyMembers.length && (
                      <p className="d-none">{t.common.membersNotListed(historyCount - historyMembers.length)}</p>
                    )}
                  </div>
                )}
              </div>
            )}
          </div>
        )}
      </section>

      <div className="d-team-folds">
        {(['activity', 'decisions'] as const).map((which) => (
          <FoldToggle key={which} open={logOpen === which} onToggle={() => setLogOpen(logOpen === which ? null : which)}>
            {which === 'activity' ? t.projectDetail.activityTracking : t.projectDetail.decisionTimeline}
          </FoldToggle>
        ))}
      </div>
      {logOpen === 'activity' && <ActivityTable activities={activities?.data} loading={activitiesLoading} t={t} />}
      {logOpen === 'decisions' && <DecisionTimeline teamId={team.id} />}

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
                  showToast(res._hint ?? (res.message || t.common.saved));
                },
              },
            );
          }}>
            <DialogHeader>
              <DialogTitle>{t.projectDetail.createTask}</DialogTitle>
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
                <p role="alert" className="text-sm text-destructive-ink">{t.common.submitFailed(runTask.error.message)}</p>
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
            </DialogHeader>
            <div className="grid gap-4 py-4">
              <div className="grid gap-2">
                <Label>{t.projectDetail.meetingTopicLabel}</Label>
                <Input value={meetingTopic} onChange={(e) => setMeetingTopic(e.target.value)} required />
              </div>
              {createMeeting.isError && (
                <p role="alert" className="text-sm text-destructive-ink">{t.common.submitFailed(createMeeting.error.message)}</p>
              )}
            </div>
            <DialogFooter>
              <Button type="submit" disabled={createMeeting.isPending || recentLoading}>
                {createMeeting.isPending ? t.common.creating : t.projectDetail.initiate}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
    </article>
  );
}
