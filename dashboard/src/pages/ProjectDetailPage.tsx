import { Link, useParams, useSearchParams } from 'react-router-dom';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { Skeleton } from '@/components/ui/skeleton';
import { SessionLaunchButton } from '@/components/session-launch/SessionLaunchButton';
import { Tabs, TabsList, TabsTrigger, TabsContent } from '@/components/ui/tabs';
import { EcosystemSettingsPanel } from '@/components/ecosystem/EcosystemSettingsPanel';
import {
  ArrowLeft,
  Info,
  Crown,
  Users,
  GitBranch,
  Lock,
  AlertTriangle,
  CheckCircle2,
} from 'lucide-react';
import { useProject, useProjectSummary } from '@/api/projects';
import type { ProjectSummary, SummaryLeader, SummarySession, SummaryWorktree } from '@/api/projects';
import { useTeams } from '@/api/teams';
import { useWorkflows } from '@/api/workflows';
import type { WorkflowRun } from '@/api/workflows';
import { NodeBadge } from '@/components/sync/NodeBadge';
import { ActiveTeamCard } from '@/components/projects/ActiveTeamCard';
import { ProjectHistory } from '@/components/projects/HistoryTeamRows';
import { useProjectSessionRuns } from '@/api/execution';
import { AgentStatusBadge } from '@/components/projects/statusBadges';
import { teamWfId } from '@/components/projects/sessionTeam';
import { agentKindLabel, readableAgentName } from '@/lib/agentPresentation';
import { LiveIndicator } from '@/components/shared/LiveIndicator';
import { ContextWatermarkBar } from '@/components/shared/ContextWatermarkBar';
import { UsageOverview } from '@/components/usage-overview/UsageOverview';
import { useT } from '@/i18n';
import { formatDate, formatDateTime } from '@/lib/datetime';
import { useHarnessChoice } from '@/lib/harnessChoice';
import { withParam } from '@/lib/searchParams';

/* ── Leader Card ── */

function SessionEvidence({ session }: { session: SummarySession }) {
  const t = useT();
  const source = session.status_source;
  const sourceLabel = source === 'cc_registry' ? t.projectDetail.sessionSourceRegistry
    : source === 'db_observation' ? t.projectDetail.sessionSourceDatabase
      : source === 'activity_only' ? t.projectDetail.sessionSourceActivity
        : source === 'codex_rollout' ? t.projectDetail.sessionSourceRollout
          : source === 'identity_only' ? t.projectDetail.sessionSourceIdentity
            : source === 'remote_observation' ? t.sync.lastKnown(
              session.last_active_at ? formatDateTime(session.last_active_at) : t.projectDetail.sessionUnknown)
              : t.projectDetail.sessionUnknown;
  return (
    <div className="mt-3 space-y-2 text-xs text-muted-foreground">
      <div className="flex flex-wrap items-center gap-x-5 gap-y-1">
        {session.origin_node !== undefined && <NodeBadge origin={session.origin_node} />}
        <span>{t.projectDetail.sessionFirstObserved}: {session.started_at ? formatDateTime(session.started_at) : t.projectDetail.sessionUnknown}</span>
        <span>{t.projectDetail.sessionLastActivity}: {session.last_active_at ? formatDateTime(session.last_active_at) : t.projectDetail.sessionUnknown}</span>
        <span>{t.projectDetail.sessionStateSource}: {sourceLabel}</span>
      </div>
      {session.in_flight_task_ids?.length > 0 && (
        <div className="flex flex-wrap gap-2">
          {session.in_flight_task_ids.map((id) => (
            <span key={id} className="font-mono" title={id}>
              {id.slice(0, 8)}
            </span>
          ))}
        </div>
      )}
    </div>
  );
}

function LeaderCard({ leaders }: { leaders: SummarySession[] }) {
  const t = useT();
  if (leaders.length === 0) {
    // 不再整卡隐藏（用户 2026-07-07：cronus 项目页"没有显示 leader 栏"）——
    // 显示空态，让每个项目页结构一致、可解释。
    return (
      <Card>
        <CardHeader className="pb-3">
          <div className="flex items-center gap-3">
            <Crown className="h-5 w-5 text-muted-foreground" />
            <CardTitle className="text-base">{t.projectDetail.currentSessions(0)}</CardTitle>
          </div>
        </CardHeader>
        <CardContent>
          <p className="text-sm text-muted-foreground">{t.projectDetail.noLeaderYet}</p>
        </CardContent>
      </Card>
    );
  }

  // 多会话并行（用户裁定 2026-07-10）：每个 CC session 一条 CEO-<英文名>，并列展示
  const anyActive = leaders.some((l) => l.activity_state === 'busy');
  return (
    <Card className={anyActive ? 'border-green-500/50 bg-green-50/30 dark:bg-green-950/10' : ''}>
      <CardHeader className="pb-3">
        <div className="flex items-center gap-3">
          <Crown className={`h-5 w-5 ${anyActive ? 'text-green-600' : 'text-muted-foreground'}`} />
          <CardTitle className="text-base">
            {t.projectDetail.currentSessions(leaders.length)}
          </CardTitle>
          {anyActive && <LiveIndicator />}
        </div>
      </CardHeader>
      <CardContent className="divide-y divide-border">
        {leaders.map((leader) => {
          const isActive = leader.activity_state === 'busy';
          return (
            <div key={`${leader.harness ?? ''}:${leader.session_id || leader.name}`} className="py-3 first:pt-0 last:pb-0">
              <div className="grid grid-cols-2 gap-4 text-sm md:grid-cols-5">
                <div>
                  <p className="text-muted-foreground">{t.projectDetail.agentName}</p>
                  <div className="flex items-center gap-2 mt-1">
                    <p className={`font-medium ${isActive ? 'text-green-700 dark:text-green-400' : ''}`} title={leader.name}>
                      {readableAgentName({ ...leader, role: 'leader' }, t.agentLive.sessionLeader, t.agentLive.unnamedAgent)}
                    </p>
                    <AgentStatusBadge status={leader.activity_state} />
                  </div>
                  <p className="mt-1 text-xs text-muted-foreground">
                    {agentKindLabel({ ...leader, role: 'leader' }, t.agentLive.harnessUnknown)}
                  </p>
                </div>
                <div>
                  <p className="text-muted-foreground">{t.projectDetail.agentModel}</p>
                  <p className="mt-1">{leader.model || '--'}</p>
                </div>
                <div>
                  <p className="text-muted-foreground">{t.projectDetail.agentSession}</p>
                  <p className="font-mono text-xs mt-1 break-all" title={leader.session_id}>{leader.session_id || t.projectDetail.noActiveSession}</p>
                </div>
                <div>
                  <p className="text-muted-foreground">{t.projectDetail.agentCurrentTask}</p>
                  <p className="mt-1">{leader.current_task || t.projectDetail.sessionCurrentTaskUnrecorded}</p>
                </div>
                <div>
                  <p className="text-muted-foreground">{t.projectDetail.inFlightTasks}</p>
                  <p className="mt-1">{leader.in_flight_tasks ?? t.projectDetail.sessionUnknown}</p>
                </div>
              </div>
              <SessionEvidence session={leader} />
              <ContextWatermarkBar watermark={leader} className="mt-3 max-w-xs" />
            </div>
          );
        })}
      </CardContent>
    </Card>
  );
}

function SessionOverview({
  summary,
  loading,
  error,
}: {
  summary?: ProjectSummary;
  loading: boolean;
  error: Error | null;
}) {
  const t = useT();
  // 不用 teams 的完成状态或 leaders 的空列表推断会话历史/结束状态。
  const sessions = summary?.sessions;
  const unavailable = Boolean(error) || !Array.isArray(sessions);
  if (loading || unavailable) {
    return (
      <Card>
        <CardHeader><CardTitle className="text-base">{t.projectDetail.sessionsTitle}</CardTitle></CardHeader>
        <CardContent>
          <p className="text-sm text-muted-foreground" role={loading ? 'status' : 'alert'}>
            {loading ? t.projectDetail.sessionsLoading : t.projectDetail.sessionsUnavailable}
            {!loading && error && ` ${error.message}`}
          </p>
        </CardContent>
      </Card>
    );
  }
  const isCurrent = (session: SummarySession) => session.live === true && session.activity_state === 'busy';
  const current = sessions!.filter(isCurrent);
  const history = sessions!.filter((session) => !isCurrent(session));
  // 后端封顶时 live 会话全留，被截掉的只会是历史记录，所以历史总数 = 封顶前总数 - 当前会话数。
  const historyTotal = summary?.sessions_truncated === true && typeof summary.session_count === 'number'
    ? Math.max(summary.session_count - current.length, history.length) : null;
  const stateLabel = (session: SummarySession) => session.activity_state === 'idle'
    ? t.projectDetail.sessionIdle : session.activity_state === 'offline'
      ? t.projectDetail.sessionOffline
      : (session.activity_state === 'busy' || session.activity_state === 'unknown') && session.status === 'busy' && session.live !== true
        ? t.projectDetail.sessionStaleBusy : t.projectDetail.sessionUnknown;
  return (
    <div className="space-y-3" aria-label={t.projectDetail.sessionsTitle}>
      <div className="space-y-1 text-xs text-muted-foreground">
        {summary?.sessions_complete !== true && <p role="alert">{t.projectDetail.sessionsIncomplete}</p>}
        <p>{t.projectDetail.linkedTasksHint}</p>
        <p>{summary?.unattributed_running_tasks == null
          ? t.projectDetail.unattributedRunningTasksUnknown
          : t.projectDetail.unattributedRunningTasks(summary.unattributed_running_tasks)}</p>
      </div>
      <LeaderCard leaders={current} />
      {sessions!.length === 0 && <p className="text-sm text-muted-foreground">{t.projectDetail.noSessions}</p>}
      {(history.length > 0 || historyTotal !== null) && (
        <details className="rounded-lg border p-4">
          <summary className="cursor-pointer text-sm font-medium">
            {historyTotal !== null
              ? t.projectDetail.historySessionsTruncated(history.length, historyTotal)
              : t.projectDetail.historySessions(history.length)}
          </summary>
          <p className="mt-2 text-xs text-muted-foreground">{t.projectDetail.sessionHistoryHint}</p>
          <div className="mt-3 divide-y divide-border">
            {history.map((session) => (
              <div key={`${session.harness ?? ''}:${session.session_id}`} className="py-3 first:pt-0 last:pb-0">
                <div className="flex flex-wrap items-center gap-2 text-sm">
                  <span className="font-medium">{readableAgentName({ ...session, role: 'leader' }, t.agentLive.sessionLeader, t.agentLive.unnamedAgent)}</span>
                  <Badge variant="outline">{stateLabel(session)}</Badge>
                  <span className="text-xs text-muted-foreground">{agentKindLabel({ ...session, role: 'leader' }, t.agentLive.harnessUnknown)}</span>
                  <span className="text-xs text-muted-foreground">{t.projectDetail.agentModel}: {session.model || t.projectDetail.sessionUnknown}</span>
                </div>
                <p className="mt-1 break-all font-mono text-xs text-muted-foreground">{session.session_id}</p>
                <p className="mt-1 text-xs text-muted-foreground">{t.projectDetail.inFlightTasks}: {session.in_flight_tasks ?? t.projectDetail.sessionUnknown}</p>
                {session.current_task && <p className="mt-1 text-xs text-muted-foreground">{t.projectDetail.agentCurrentTask}: {session.current_task}</p>}
                <SessionEvidence session={session} />
              </div>
            ))}
          </div>
        </details>
      )}
    </div>
  );
}

/* ── Worktree Card ── */

// 脱敏展示：只截取 .claude/worktrees/ 之后的相对片段，不暴露本机绝对路径全貌
// （docs/worktree-governance-design.md §4/(c) 前端一节明确要求）。
function shortenWorktreePath(path: string): string {
  const marker = '.claude/worktrees/';
  const idx = path.indexOf(marker);
  if (idx === -1) return path;
  return path.slice(idx);
}

function WorktreeCard({ worktrees }: { worktrees: SummaryWorktree[] | null | undefined }) {
  const t = useT();
  if (!worktrees || worktrees.length === 0) return null;

  return (
    <Card>
      <CardHeader className="pb-3">
        <div className="flex items-center gap-3">
          <GitBranch className="h-5 w-5 text-muted-foreground" />
          <CardTitle className="text-base">
            {t.projectDetail.worktrees}
            {worktrees.length > 1 ? ` ×${worktrees.length}` : ''}
          </CardTitle>
        </div>
      </CardHeader>
      <CardContent className="divide-y divide-border">
        {worktrees.map((wt) => (
          <div key={wt.path} className="flex flex-wrap items-center justify-between gap-2 py-2.5 text-sm first:pt-0 last:pb-0">
            <div className="min-w-0 flex-1">
              <p className="truncate font-mono text-xs" title={wt.path}>
                {shortenWorktreePath(wt.path)}
              </p>
              <p className="mt-0.5 text-xs text-muted-foreground">
                {wt.branch ?? t.projectDetail.worktreeDetached} · {wt.head}
              </p>
            </div>
            <div className="flex shrink-0 items-center gap-1.5">
              {wt.locked && (
                <Badge variant="outline" className="gap-1 text-xs bg-blue-50 text-blue-700 border-blue-200 dark:bg-blue-950/30 dark:text-blue-300">
                  <Lock className="h-3 w-3" />
                  {t.projectDetail.worktreeLocked}
                </Badge>
              )}
              {wt.dirty && (
                <Badge variant="outline" className="gap-1 text-xs bg-red-50 text-red-700 border-red-200 dark:bg-red-950/30 dark:text-red-300">
                  <AlertTriangle className="h-3 w-3" />
                  {t.projectDetail.worktreeDirty}
                </Badge>
              )}
              {wt.merged === false && (
                <Badge variant="outline" className="gap-1 text-xs bg-yellow-50 text-yellow-700 border-yellow-200 dark:bg-yellow-950/30 dark:text-yellow-300">
                  <AlertTriangle className="h-3 w-3" />
                  {t.projectDetail.worktreeUnmerged}
                </Badge>
              )}
              {!wt.dirty && wt.merged === true && (
                <Badge variant="outline" className="gap-1 text-xs bg-green-50 text-green-700 border-green-200 dark:bg-green-950/30 dark:text-green-300">
                  <CheckCircle2 className="h-3 w-3" />
                  {t.projectDetail.worktreeClean}
                </Badge>
              )}
            </div>
          </div>
        ))}
      </CardContent>
    </Card>
  );
}

/* ── Main Page ── */

export function ProjectDetailPage() {
  const t = useT();
  const { projectId } = useParams<{ projectId: string }>();
  const [search, setSearch] = useSearchParams();
  const [harness] = useHarnessChoice();
  const tab = search.get('tab');
  const activeTab = tab === 'usage' || tab === 'ecosystem' ? tab : 'teams';
  const { data: projectData, isLoading: projectLoading, error: projectError } = useProject(projectId ?? '');
  const { data: teamsData } = useTeams();
  const { data: projSummary, isLoading: summaryLoading, error: summaryError } = useProjectSummary(projectId ?? '');
  // 方案 A：本项目 workflow run 按 wf_id 索引供团队行内摘要使用。
  // limit 必须 ≤ 后端 Query(le=200)——曾传 500 触发 422 被前端静默兜底成
  // 空列表，摘要条/泳道链接整体消失（2026-07-08 实录）。
  const { data: projectRuns } = useWorkflows({ project_id: projectId ?? '', limit: 200 });
  const runByWfId: Record<string, WorkflowRun> = {};
  for (const r of projectRuns ?? []) runByWfId[r.wf_id] = r;

  const project = projectData?.data;
  const allTeams = teamsData?.data ?? [];
  // session 队标题按全部已记录会话找 CEO 名；leaders 只含忙碌会话，仅作旧版 API 的兜底。
  const sessionOwners: SummaryLeader[] | null | undefined = projSummary?.sessions ?? projSummary?.leaders;

  const activeTeams = allTeams.filter((tm) => tm.project_id === projectId && tm.status === 'active');
  // Finished teams are paged by the server; the first page's total is the count here.
  const { data: historyPage } = useProjectSessionRuns(projectId ?? '', undefined, false);

  if (projectLoading) {
    return (
      <div className="space-y-6">
        <Skeleton className="h-8 w-48" />
        <Skeleton className="h-32 w-full" />
        <Skeleton className="h-48 w-full" />
      </div>
    );
  }

  if (projectError || !project) {
    return (
      <div className="space-y-6">
        <Button variant="ghost" render={<Link to="/projects" />}>
          <ArrowLeft className="mr-2 h-4 w-4" /> {t.projectDetail.backToList}
        </Button>
        <div className="py-12 text-center">
          <p className="text-sm text-destructive">
            {projectError ? t.projectDetail.backToList + ': ' + projectError.message : t.projectDetail.projectNotFound}
          </p>
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      {/* Back */}
      <Button variant="ghost" className="-ml-2" render={<Link to="/projects" />}>
        <ArrowLeft className="mr-2 h-4 w-4" /> {t.projectDetail.backToList}
      </Button>

      {/* Project Info */}
      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex min-w-0 items-center gap-3">
              <Info className="size-5 shrink-0 text-muted-foreground" />
              <CardTitle className="break-words">{project.name}</CardTitle>
            </div>
            <SessionLaunchButton key={project.id} cwd={project.root_path} />
          </div>
        </CardHeader>
        <CardContent>
          <div className="space-y-4 text-sm">
            {/* 描述：占满整行，长文本可读性最优 */}
            <div>
              <p className="text-muted-foreground">{t.projectDetail.description}</p>
              <p className="mt-1 leading-relaxed whitespace-pre-wrap">{project.description || '--'}</p>
            </div>
            {/* 三个统计：紧凑成一排（各占数字宽度），上方细分隔线 */}
            <div className="flex flex-wrap items-baseline gap-x-8 gap-y-2 border-t pt-3">
              <div className="flex items-baseline gap-2">
                <span className="text-muted-foreground">{t.projectDetail.activeTeams}</span>
                <span className="font-medium tabular-nums">{activeTeams.length} {t.projectDetail.teamsUnit}</span>
              </div>
              <div className="flex items-baseline gap-2">
                <span className="text-muted-foreground">{t.projectDetail.historyTeams}</span>
                <span className="font-medium tabular-nums">{historyPage?.total ?? '–'} {t.projectDetail.teamsUnit}</span>
              </div>
              <div className="flex items-baseline gap-2">
                <span className="text-muted-foreground">{t.projectDetail.sessionsCount}</span>
                <span className="font-medium tabular-nums">
                  {!summaryError && Array.isArray(projSummary?.sessions) ? projSummary?.session_count ?? '–' : '–'} {t.projectDetail.teamsUnit}
                </span>
              </div>
              <div className="flex items-baseline gap-2">
                <span className="text-muted-foreground">{t.projectDetail.createdAt}</span>
                <span className="font-medium tabular-nums">{formatDate(project.created_at)}</span>
              </div>
            </div>
          </div>
        </CardContent>
      </Card>

      {/* Tabs: 团队总览 / 用量 / Ecosystem 设置 */}
      <Tabs value={activeTab} onValueChange={(value: string) => setSearch(withParam('tab', value === 'teams' ? '' : value), { replace: true })}>
        <TabsList variant="line" className="gap-3">
          <TabsTrigger value="teams">{t.projectDetail.tabTeams}</TabsTrigger>
          <TabsTrigger value="usage">{t.projectDetail.tabUsage}</TabsTrigger>
          <TabsTrigger value="ecosystem">{t.projectDetail.tabEcosystem}</TabsTrigger>
        </TabsList>

        <TabsContent value="teams" className="mt-4 space-y-6">
          <SessionOverview summary={projSummary} loading={summaryLoading} error={summaryError} />

          {/* Worktrees */}
          <WorktreeCard worktrees={projSummary?.worktrees} />

          {/* Active Teams */}
          {activeTeams.length > 0 ? (
            <div className="space-y-4">
              {activeTeams.map((team) => {
                const wid = teamWfId(team);
                return (
                  <ActiveTeamCard
                    key={team.id}
                    team={team}
                    run={wid ? runByWfId[wid] : undefined}
                    sessions={sessionOwners}
                  />
                );
              })}
            </div>
          ) : (
            <Card>
              <CardContent className="py-8 text-center">
                <Users className="mx-auto h-8 w-8 text-muted-foreground/50 mb-3" />
                <p className="text-sm text-muted-foreground">
                  {t.projectDetail.noActiveTeams}
                </p>
              </CardContent>
            </Card>
          )}

          {/* Completed Teams */}
          {projectId && <ProjectHistory projectId={projectId} sessions={sessionOwners} />}
        </TabsContent>

        <TabsContent value="usage" className="mt-4">
          <UsageOverview
            project={project.id}
            heading={(
              <p className="flex flex-wrap gap-x-3 text-sm text-muted-foreground">
                {t.usageOverview.amountBasis}
                <Link to={`/usage/overview?${withParam('harness', harness)(new URLSearchParams({ project: project.id }))}`}
                  className="text-primary underline underline-offset-2">
                  {t.usageOverview.openPage}
                </Link>
              </p>
            )}
          />
        </TabsContent>

        <TabsContent value="ecosystem" className="mt-4">
          {projectId && <EcosystemSettingsPanel projectId={projectId} />}
        </TabsContent>
      </Tabs>
    </div>
  );
}
