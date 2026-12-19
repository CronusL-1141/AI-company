import { useMemo, useState } from 'react';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { Skeleton } from '@/components/ui/skeleton';
import { FoldToggle } from '@/components/desk/Fold';
import { Tally } from '@/components/desk/Tally';
import { RelativeTime } from '@/components/shared/RelativeTime';
import { TeamsNotListed } from '@/components/teams/TeamsNotListed';
import { useTeamNames } from '@/api/teams';
import { useProjects } from '@/api/projects';
import { useT, type Translations } from '@/i18n';
import {
  useToolUsage,
  useAgentProductivity,
  useActivityTimeline,
  useEfficiencyMetrics,
  type EfficiencyMetrics,
  type TimelineItem,
  type ToolUsageItem,
} from '@/api/analytics';
import { parseServerTime } from '@/lib/datetime';
import { toolColours } from '@/lib/seriesColours';

const RANKING_PAGE_SIZE = 20;
/** Tools shown before the rest are folded; one more than this is shown whole. */
const TOOLS_SHOWN = 8;
const ALL = '__all__';

type Texts = Translations['analytics'];

/** A tool as a person reads it: an MCP tool by its own name, its server beside it; the full name on hover. */
function toolName(name: string): { name: string; server: string | null } {
  const mcp = /^mcp__(.+?)__(.+)$/.exec(name);
  return mcp ? { name: mcp[2], server: mcp[1] } : { name, server: null };
}

function completionTime(hours: number | null, t: Texts): string | null {
  if (hours === null) return null;
  return hours < 1 ? t.timeMinutes(Math.round(hours * 60)) : t.timeHours(hours);
}

function Figures({ tools, agents, efficiency, t }: {
  tools: ToolUsageItem[] | undefined;
  agents: number | null;
  efficiency: EfficiencyMetrics | undefined;
  t: Texts;
}) {
  const top = tools?.length ? tools.reduce((a, b) => (a.count > b.count ? a : b)) : null;
  const tasks = efficiency?.task_completion;
  return (
    <section className="d-panel" aria-label={t.figures}>
      <Tally items={[
        { key: 'activities', label: t.totalActivities, value: tools ? tools.reduce((sum, row) => sum + row.count, 0) : null },
        { key: 'agents', label: t.observedAgents, value: agents },
        { key: 'tool', label: t.topTool, value: top ? toolName(top.tool_name).name : null, hint: top?.tool_name },
        { key: 'rate', label: t.taskCompletionRate, value: tasks ? `${Math.round(tasks.completion_rate * 100)}%` : null,
          note: tasks ? t.completedOf(tasks.completed_tasks, tasks.total_tasks) : undefined },
        { key: 'time', label: t.avgCompletionTime, value: tasks ? completionTime(tasks.avg_completion_hours, t) : null },
        { key: 'per-task', label: t.avgToolsPerTask, value: efficiency?.avg_tools_per_task ?? null },
      ]} />
    </section>
  );
}

/** The last 24 hours, an hour a column, each hour on this computer's clock. */
function DayChart({ timeline, t }: { timeline: TimelineItem[] | undefined; t: Texts }) {
  const most = Math.max(1, ...(timeline ?? []).map((item) => item.count));
  return (
    <section className="d-panel d-chart" aria-labelledby="analytics-day">
      <header><h2 id="analytics-day">{t.activityTimeline}</h2>
        {timeline && <span className="aside">{t.dayTotal(timeline.reduce((sum, item) => sum + item.count, 0))}</span>}
      </header>
      {!timeline && <Skeleton className="h-28 w-full" />}
      {timeline?.length === 0 && <p className="d-none">{t.noTimelineData}</p>}
      {Boolean(timeline?.length) && (
        <div className="d-hours">
          {timeline!.map((item, index) => {
            // The service names each bucket by its UTC hour; shown on the reader's clock.
            const bucket = parseServerTime(item.hour);
            const hour = bucket ? bucket.getHours() : item.hour;
            return (
              <div key={index} className="d-hour" title={t.timeTooltip(hour, item.count)}>
                <span className="d-hour-bar"><i style={{ height: `${(item.count / most) * 100}%` }} /></span>
                <span className="num">{String(hour).padStart(2, '0')}</span>
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
}

function ToolPanel({ tools, t }: { tools: ToolUsageItem[] | undefined; t: Texts }) {
  const [all, setAll] = useState(false);
  const rows = tools ?? [];
  const most = Math.max(1, ...rows.map((row) => row.count));
  const folds = rows.length > TOOLS_SHOWN + 1;
  return (
    <section className="d-panel" aria-labelledby="analytics-tools">
      <h2 id="analytics-tools" className="d-head">{t.toolDistribution}{tools && <i className="num">{t.toolKinds(rows.length)}</i>}</h2>
      {!tools && <Skeleton className="h-40 w-full" />}
      {tools?.length === 0 && <p className="d-none">{t.noToolData}</p>}
      <ul className="d-bars">
        {(folds && !all ? rows.slice(0, TOOLS_SHOWN) : rows).map((row) => {
          const shown = toolName(row.tool_name);
          return (
            <li key={row.tool_name} title={row.tool_name}>
              <span className="cut">{shown.server && <span className="lead">{shown.server}</span>}{shown.name}</span>
              <span className="num">{row.count.toLocaleString()}</span>
              <i className={toolColours(row.tool_name).bar} style={{ width: `max(2px, ${(row.count / most) * 100}%)` }} />
            </li>
          );
        })}
      </ul>
      {folds && <FoldToggle open={all} onToggle={() => setAll(!all)}>{t.moreTools(rows.length - TOOLS_SHOWN)}</FoldToggle>}
    </section>
  );
}

/** The agents with the most activity, a page at a time. */
function AgentPanel({ page, offset, onPage, t }: {
  page: ReturnType<typeof useAgentProductivity>;
  offset: number;
  onPage: (offset: number) => void;
  t: Translations;
}) {
  const a = t.analytics;
  const rows = page.data?.data ?? [];
  const total = page.data?.total ?? 0;
  const busy = page.isFetching === true;
  return (
    <section className="d-panel" aria-labelledby="analytics-agents">
      <h2 id="analytics-agents" className="d-head">{a.agentRanking}</h2>
      {!page.data && <Skeleton className="h-40 w-full" />}
      {page.data && rows.length === 0 && <p className="d-none">{a.noAgentData}</p>}
      <ul className="d-rows">
        {rows.map((agent) => (
          <li key={agent.agent_id} className="d-row" title={agent.agent_id}>
            <span className="d-what"><strong className="cut">{agent.agent_name}</strong></span>
            <span className="d-meta num text-xs">
              <span>{a.activityCount(agent.activity_count)}</span>
              <span>{a.toolKinds(agent.tools_used)}</span>
              <RelativeTime date={agent.last_active} />
            </span>
          </li>
        ))}
      </ul>
      {total > 0 && (
        <div className="d-bar" aria-live="polite">
          <span className="d-meta num">{offset + 1}–{Math.min(offset + rows.length, total)} / {total}</span>
          <span className="end flex gap-2">
            <button type="button" className="d-btn" disabled={offset === 0 || busy}
              onClick={() => onPage(Math.max(0, offset - RANKING_PAGE_SIZE))}>{t.common.previous}</button>
            <button type="button" className="d-btn" disabled={offset + RANKING_PAGE_SIZE >= total || busy}
              onClick={() => onPage(offset + RANKING_PAGE_SIZE)}>{t.common.next}</button>
          </span>
        </div>
      )}
    </section>
  );
}

function TopAgents({ efficiency, t }: { efficiency: EfficiencyMetrics | undefined; t: Texts }) {
  const rows = efficiency?.top_agents ?? [];
  return (
    <section className="d-panel" aria-labelledby="analytics-top">
      <h2 id="analytics-top" className="d-head">{t.topAgents}</h2>
      {!efficiency && <Skeleton className="h-24 w-full" />}
      {efficiency && rows.length === 0 && <p className="d-none">{t.noEfficiencyData}</p>}
      <ul className="d-rows grid">
        {rows.map((agent) => (
          <li key={agent.agent_id} className="d-row" title={agent.agent_id}>
            <span className="d-what"><strong className="cut">{agent.agent_name}</strong></span>
            <span className="d-meta num text-xs">
              <span>{t.activityCount(agent.activity_count)}</span>
              <span>{t.activeHours(agent.span_hours)}</span>
              <span>{t.perHour(agent.activities_per_hour)}</span>
            </span>
          </li>
        ))}
      </ul>
    </section>
  );
}

/**
 * /analytics: how much the agents did, what with, who most, and when in the last day. The team list
 * is read when its picker opens: it is the page's largest answer and most visits never pick a team.
 */
export function AnalyticsPage() {
  const all = useT();
  const t = all.analytics;
  const { data: projectsData, error: projectsError } = useProjects();
  const projects = projectsData?.data ?? [];
  const [projectId, setProjectId] = useState(ALL);
  const [teamId, setTeamId] = useState(ALL);
  const [teamsWanted, setTeamsWanted] = useState(false);
  const [rankingPage, setRankingPage] = useState({ scope: '', offset: 0 });

  const activeProjectId = projectId === ALL ? undefined : projectId;
  const teamNames = useTeamNames(activeProjectId ?? '', teamsWanted);
  const teams = useMemo(() => teamNames.data?.data ?? [], [teamNames.data]);
  // A team of another project is no longer picked.
  const activeTeamId = teamId !== ALL && teams.some((team) => team.id === teamId) ? teamId : undefined;
  const scope = `${activeProjectId ?? ''}/${activeTeamId ?? ''}`;
  const rankingOffset = rankingPage.scope === scope ? rankingPage.offset : 0;
  const ranking = useAgentProductivity(activeTeamId, activeProjectId, rankingOffset, RANKING_PAGE_SIZE);
  const tools = useToolUsage(activeTeamId, activeProjectId);
  const timeline = useActivityTimeline(activeTeamId, 24, activeProjectId);
  const efficiency = useEfficiencyMetrics(activeTeamId, activeProjectId);
  const error = projectsError ?? teamNames.error ?? tools.error ?? ranking.error ?? timeline.error ?? efficiency.error;

  // Polling can remove the last page: go back to the nearest page there is, in this render.
  if (ranking.data && rankingOffset >= ranking.data.total && rankingOffset > 0) {
    setRankingPage({ scope, offset: Math.floor(Math.max(0, ranking.data.total - 1) / RANKING_PAGE_SIZE) * RANKING_PAGE_SIZE });
  }

  return (
    <div className="d-page">
      <div className="d-bar">
        <Select value={projectId} onValueChange={(value) => { setProjectId(value ?? ALL); setTeamId(ALL); }}>
          <SelectTrigger size="sm" aria-label={all.common.allProjects}><SelectValue /></SelectTrigger>
          <SelectContent>
            <SelectItem value={ALL}>{all.common.allProjects}</SelectItem>
            {projects.map((p) => <SelectItem key={p.id} value={p.id}>{p.name}</SelectItem>)}
          </SelectContent>
        </Select>
        <Select value={activeTeamId ?? ALL} onValueChange={(value) => setTeamId(value ?? ALL)}
          onOpenChange={(open) => { if (open) setTeamsWanted(true); }}>
          <SelectTrigger size="sm" aria-label={t.selectTeam}><SelectValue /></SelectTrigger>
          <SelectContent>
            <SelectItem value={ALL}>{t.allTeams}</SelectItem>
            {teamNames.isLoading && <p className="d-none px-2">{all.common.loading}</p>}
            {teamNames.data && teams.length === 0 && <p className="d-none px-2">{t.noTeamData}</p>}
            {teams.map((team) => <SelectItem key={team.id} value={team.id}>{team.name}</SelectItem>)}
            <TeamsNotListed count={(teamNames.data?.total ?? 0) - teams.length} />
          </SelectContent>
        </Select>
      </div>
      {error && <p role="alert" className="d-trouble inline">{all.common.loadFailed(error.message)}</p>}
      <Figures tools={tools.data} agents={ranking.data?.total ?? null} efficiency={efficiency.data} t={t} />
      <DayChart timeline={timeline.data} t={t} />
      <div className="d-sides">
        <ToolPanel tools={tools.data} t={t} />
        <AgentPanel page={ranking} offset={rankingOffset} onPage={(offset) => setRankingPage({ scope, offset })} t={all} />
      </div>
      <TopAgents efficiency={efficiency.data} t={t} />
    </div>
  );
}
