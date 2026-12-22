import { Link, useParams, useSearchParams } from 'react-router-dom';
import { AlertTriangle, CheckCircle2, ChevronLeft, Lock } from 'lucide-react';
import { Skeleton } from '@/components/ui/skeleton';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { figures } from '@/components/desk/deskModel';
import { FiguresToWall } from '@/components/desk/ToWall';
import { useDeskOverview } from '@/components/desk/useDeskOverview';
import { wallHref } from '@/components/tasks/wallAddress';
import { buttonVariants } from '@/components/ui/button';
import { EcosystemSettingsPanel } from '@/components/ecosystem/EcosystemSettingsPanel';
import { ActiveTeamCard } from '@/components/projects/ActiveTeamCard';
import { ProjectHistory } from '@/components/projects/HistoryTeamRows';
import { SessionCard, SessionEvidence, ShortSessionId } from '@/components/projects/SessionCard';
import { isSessionKind, teamSessionId } from '@/components/projects/sessionTeam';
import { SessionLaunchButton } from '@/components/session-launch/SessionLaunchButton';
import { UsageOverview } from '@/components/usage-overview/UsageOverview';
import { useProjectSessionRuns } from '@/api/execution';
import { useProject, useProjectSummary } from '@/api/projects';
import type { ProjectSummary, SummaryLeader, SummarySession, SummaryWorktree } from '@/api/projects';
import { useActiveTeams } from '@/api/teams';
import { useT } from '@/i18n';
import { agentKindLabel, sessionName } from '@/lib/agentPresentation';
import { formatDate } from '@/lib/datetime';
import { useHarnessChoice } from '@/lib/harnessChoice';
import { withParam } from '@/lib/searchParams';
import type { Team } from '@/types';
import { FoldBox } from '@/components/desk/Fold';

/* ── Sessions ── */

/** The recorded sessions that are not at work now (idle, offline or unknown), folded. */
function SessionHistory({ summary, history, currentCount }: { summary: ProjectSummary; history: SummarySession[]; currentCount: number }) {
  const t = useT();
  const d = t.projectDetail;
  // 后端封顶时 live 会话全留，被截掉的只会是历史记录，所以历史总数 = 封顶前总数 - 当前会话数。
  const historyTotal = summary.sessions_truncated === true && typeof summary.session_count === 'number'
    ? Math.max(summary.session_count - currentCount, history.length) : null;
  if (history.length === 0 && historyTotal === null) return null;
  const stateLabel = (session: SummarySession) => session.activity_state === 'idle'
    ? d.sessionIdle : session.activity_state === 'offline'
      ? d.sessionOffline
      : (session.activity_state === 'busy' || session.activity_state === 'unknown') && session.status === 'busy' && session.live !== true
        ? d.sessionStaleBusy : d.sessionUnknown;
  const name = (session: SummarySession) => sessionName(session, t.agentLive.sessionLeader, t.agentLive.unnamedAgent);
  const kind = (session: SummarySession) => agentKindLabel({ ...session, role: 'leader' }, t.agentLive.harnessUnknown);
  return (
    <FoldBox section="session-history" label={<span className="num" title={d.sessionHistoryHint}>{historyTotal !== null
      ? d.historySessionsTruncated(history.length, historyTotal) : d.historySessions(history.length)}</span>}>
      <div className="d-list d-fold-body">
        {history.map((session) => (
          <div key={`${session.harness ?? ''}:${session.session_id}`} className="d-list-item">
            <p className="d-meta num">
              <strong className="line-clamp-1 break-all text-foreground" title={session.title || session.name}>{name(session)}</strong>
              <span className="d-tag mute">{stateLabel(session)}</span>
              {kind(session) !== name(session) && <span>{kind(session)}</span>}
              <span>{d.agentModel}: {session.model || d.sessionUnknown}</span>
              <span>{d.agentSession} <ShortSessionId id={session.session_id} /></span>
              <span>{d.inFlightTasks}: {session.in_flight_tasks ?? d.sessionUnknown}</span>
              {session.current_task && <span className="cut">{d.agentCurrentTask}: {session.current_task}</span>}
            </p>
            <SessionEvidence session={session} />
          </div>
        ))}
      </div>
    </FoldBox>
  );
}

/** Tasks in progress that no session could be matched to: said when there are some, and when that is not known. */
function UnmatchedTasks({ count }: { count: number | null | undefined }) {
  const d = useT().projectDetail;
  if (count === 0) return null;
  return <span title={d.linkedTasksHint}>{count == null ? d.unattributedRunningTasksUnknown : d.unattributedRunningTasks(count)}</span>;
}

/** Who is at work in the project: each current session with its own team, then the other teams at work. */
function AtWork({ summary, loading, error, teams, teamsLoading, owners }: {
  summary?: ProjectSummary;
  loading: boolean;
  error: Error | null;
  teams: Team[] | undefined;
  teamsLoading: boolean;
  owners: SummaryLeader[] | null | undefined;
}) {
  const t = useT();
  const d = t.projectDetail;
  // 不用 teams 的完成状态或 leaders 的空列表推断会话历史/结束状态。
  const sessions = summary?.sessions;
  const known = !error && Array.isArray(sessions);
  const isCurrent = (session: SummarySession) => session.live === true && session.activity_state === 'busy';
  const current = known ? sessions!.filter(isCurrent) : [];
  const history = known ? sessions!.filter((session) => !isCurrent(session)) : [];
  // A session's container team is drawn inside that session's card.
  const teamOf = new Map<string, Team>();
  for (const team of teams ?? []) {
    const id = isSessionKind(team) ? teamSessionId(team, owners) : undefined;
    if (id && current.some((session) => session.session_id === id)) teamOf.set(id, team);
  }
  const paired = new Set([...teamOf.values()].map((team) => team.id));
  // One list, each team keyed by itself: a team whose session goes idle moves from beside it to
  // the other teams as the same card, its open dialog and its draft kept.
  const cards = [
    ...current.map((session) => {
      const team = teamOf.get(session.session_id);
      return team
        ? <ActiveTeamCard key={`team:${team.id}`} team={team} sessions={owners} session={session} />
        : <SessionCard key={`session:${session.harness ?? ''}:${session.session_id}`} session={session} />;
    }),
    ...(teams ?? []).filter((team) => !paired.has(team.id))
      .map((team) => <ActiveTeamCard key={`team:${team.id}`} team={team} sessions={owners} />),
  ];

  return (
    <section className="d-work" aria-label={d.sessionsTitle}>
      <h3 className="d-head">{d.currentSessions}<i className="num">{known ? current.length : '—'}</i></h3>
      <p className="d-meta num">
        {loading ? <span role="status">{d.sessionsLoading}</span>
          : !known ? <span role="alert" className="bad">{d.sessionsUnavailable}{error && ` ${error.message}`}</span>
            : <>
              {summary?.sessions_complete !== true && <span role="alert" className="warn">{d.sessionsIncomplete}</span>}
              <UnmatchedTasks count={summary?.unattributed_running_tasks} />
            </>}
      </p>
      {known && current.length === 0 && <p className="d-none">{d.noLeaderYet}</p>}
      {cards}
      {teams?.length === 0 && current.length === 0 && <p className="d-none">{d.noActiveTeams}</p>}
      {!teams && <p className="d-none">{teamsLoading ? t.common.loading : t.common.notLoaded}</p>}
      {known && sessions!.length === 0 && <p className="d-none">{d.noSessions}</p>}
      {known && <SessionHistory summary={summary!} history={history} currentCount={current.length} />}
    </section>
  );
}

/* ── Worktrees ── */

// 脱敏展示：只截取 .claude/worktrees/ 之后的相对片段，不暴露本机绝对路径全貌
// （docs/worktree-governance-design.md §4/(c) 前端一节明确要求）。
function shortenWorktreePath(path: string): string {
  const marker = '.claude/worktrees/';
  const idx = path.indexOf(marker);
  if (idx === -1) return path;
  return path.slice(idx);
}

/** The project's worktrees as one line of counts, the list folded under it. */
function Worktrees({ worktrees }: { worktrees: SummaryWorktree[] | null | undefined }) {
  const d = useT().projectDetail;
  if (!worktrees || worktrees.length === 0) return null;
  const dirty = worktrees.filter((wt) => wt.dirty).length;
  const unmerged = worktrees.filter((wt) => wt.merged === false).length;
  return (
    <FoldBox section="worktrees" label={(
      <span className="d-meta num">
        <span>{d.worktrees} {worktrees.length}</span>
        {dirty > 0 && <span className="bad">{d.worktreeDirty} {dirty}</span>}
        {unmerged > 0 && <span className="warn">{d.worktreeUnmerged} {unmerged}</span>}
      </span>
    )}>
      <div className="d-list d-fold-body">
        {worktrees.map((wt) => (
          <div key={wt.path} className="d-list-item row">
            <div className="min-w-0 flex-1">
              <p className="truncate font-mono text-xs" title={wt.path}>{shortenWorktreePath(wt.path)}</p>
              <p className="sub">{wt.branch ?? d.worktreeDetached} · {wt.head}</p>
            </div>
            <div className="flex shrink-0 flex-wrap items-center gap-1.5">
              {wt.locked && <span className="d-tag bg-info-soft text-info-ink" title={wt.locked_reason ?? undefined}><Lock className="h-3 w-3 mr-1" />{d.worktreeLocked}</span>}
              {wt.dirty && <span className="d-tag bad"><AlertTriangle className="h-3 w-3 mr-1" />{d.worktreeDirty}</span>}
              {wt.merged === false && <span className="d-tag warn"><AlertTriangle className="h-3 w-3 mr-1" />{d.worktreeUnmerged}</span>}
              {!wt.dirty && wt.merged === true && <span className="d-tag ok"><CheckCircle2 className="h-3 w-3 mr-1" />{d.worktreeClean}</span>}
            </div>
          </div>
        ))}
      </div>
    </FoldBox>
  );
}

/* ── Main Page ── */

/** One project: where its tasks stand, who is at work in it now, and its usage and ecosystem settings. */
export function ProjectDetailPage() {
  const t = useT();
  const d = t.projectDetail;
  const { projectId = '' } = useParams<{ projectId: string }>();
  const [search, setSearch] = useSearchParams();
  const [harness] = useHarnessChoice();
  const tab = search.get('tab');
  // An old address (?tab=teams or a tab that no longer exists) opens the first tab.
  const activeTab = tab === 'usage' || tab === 'ecosystem' ? tab : 'teams';
  const { data: projectData, isLoading: projectLoading, error: projectError } = useProject(projectId);
  const { data: activeTeams, isLoading: teamsLoading } = useActiveTeams(projectId);
  const { data: summary, isLoading: summaryLoading, error: summaryError } = useProjectSummary(projectId);
  const { data: overview } = useDeskOverview();
  // Finished teams are paged by the server; the first page's total is the count here.
  const { data: historyPage } = useProjectSessionRuns(projectId, undefined, false);

  const project = projectData?.data;
  // session 队标题按全部已记录会话找 CEO 名；leaders 只含忙碌会话，仅作旧版 API 的兜底。
  const owners: SummaryLeader[] | null | undefined = summary?.sessions ?? summary?.leaders;
  const crumb = (
    <Link className="d-crumb" to="/projects"><ChevronLeft aria-hidden="true" />{d.backToList}</Link>
  );

  if (projectLoading) {
    return (
      <div className="d-page">
        <Skeleton className="h-8 w-48" />
        <Skeleton className="h-32 w-full" />
        <Skeleton className="h-48 w-full" />
      </div>
    );
  }
  if (projectError || !project) {
    return (
      <div className="d-page">
        {crumb}
        <p role="alert" className="d-trouble inline">{projectError ? t.common.loadFailed(projectError.message) : d.projectNotFound}</p>
      </div>
    );
  }

  const counts = overview ? figures(overview, project.id) : { done: null, doing: null, stuck: null, todo: null };
  const sessionCount = !summaryError && Array.isArray(summary?.sessions) ? summary?.session_count ?? '—' : '—';
  return (
    <div className="d-page">
      <header className="d-phead">
        <div className="d-ttl">
          {crumb}
          <h2>{project.name}</h2>
          {project.description && <p className="desc">{project.description}</p>}
        </div>
        <Link className={buttonVariants({ variant: 'outline' })} to={wallHref(project.id)}>{t.nav.tasks}</Link>
        <SessionLaunchButton key={project.id} cwd={project.root_path} />
      </header>

      <section className="d-panel" aria-label={d.standing}>
        <FiguresToWall projectId={project.id} counts={counts} />
        <p className="d-meta num">
          <span>{d.activeTeams} {activeTeams?.length ?? '—'}</span>
          <span>{d.historyTeams} {historyPage?.total ?? '—'}</span>
          <span>{d.sessionsCount} {sessionCount}</span>
          <span>{d.createdOn(formatDate(project.created_at))}</span>
        </p>
      </section>

      <Tabs value={activeTab} onValueChange={(value: string) => setSearch(withParam('tab', value === 'teams' ? '' : value), { replace: true })}>
        <TabsList variant="line" className="gap-3">
          <TabsTrigger value="teams">{d.tabTeams}</TabsTrigger>
          <TabsTrigger value="usage">{d.tabUsage}</TabsTrigger>
          <TabsTrigger value="ecosystem">{d.tabEcosystem}</TabsTrigger>
        </TabsList>

        <TabsContent value="teams" className="d-tab">
          <AtWork summary={summary} loading={summaryLoading} error={summaryError} teams={activeTeams} teamsLoading={teamsLoading} owners={owners} />
          <Worktrees worktrees={summary?.worktrees} />
          <ProjectHistory projectId={project.id} sessions={owners} />
        </TabsContent>

        <TabsContent value="usage" className="d-tab">
          <UsageOverview
            project={project.id}
            lead={(
              <Link to={`/usage/overview?${withParam('harness', harness)(new URLSearchParams({ project: project.id }))}`}
                className="d-btn">
                {t.usageOverview.openPage}
              </Link>
            )}
          />
        </TabsContent>

        <TabsContent value="ecosystem" className="d-tab">
          <EcosystemSettingsPanel projectId={project.id} />
        </TabsContent>
      </Tabs>
    </div>
  );
}
