import type { SummaryLeader } from '@/api/projects';
import type { Team } from '@/types';

/* ── Session Container Team (kind=session) ──
 * 会话容器队：CC 会话启动时自动建的兜底队（hook_translator._find_or_create_session_team，
 * config.kind='session'，队名 session-<sid8>），与 workflow 队（kind='workflow'）是两类
 * 互斥的非 team CRUD 容器，不该共用同一套卡片模板——否则套 workflow 卡片会因缺 run 数据
 * 渲染残缺（用户 2026-07-14 需求，任务 11463815 三症）。 */

// session-<sid8> 队名模式——8 位十六进制 session id 前缀，不会与 workflow-session-<sid8>
// 兜底队（不同前缀）或常规手工命名的队（8 位纯 hex 撞车概率可忽略）混淆。
const SESSION_TEAM_NAME_RE = /^session-[0-9a-f]{8}$/;

/** kind=session 判定：优先信后端创建时打的 config.kind 标记；实测发现存量队（早于该
 *  标记上线，或走了未打标签的创建路径——如本项目页自身所在的 session-cd8423a5，
 *  config 为空对象）没有这个字段，退化按队名模式 session-<sid8> 识别，与后端
 *  hook_translator._team_owned_by_session 的同款 legacy 兜底思路一致。 */
export function isSessionKind(team: Team): boolean {
  if (team.config?.kind === 'session') return true;
  return SESSION_TEAM_NAME_RE.test(team.name);
}

/** 按 session_id 把 session 容器队匹配到 project_summary 会话记录里的 CEO 条目——
 *  优先用创建时打的 owner_session_id（新队权威口径），legacy 队（无该字段）退化到按
 *  队名 session-<sid8> 匹配（与后端 hook_translator._team_owned_by_session 同规则）。
 *  传入的是 sessions（含空闲、离线的已记录会话），不是只剩忙碌会话的 leaders：
 *  否则 owner 每轮对话结束转空闲时标题就退回原始队名。 */
export function matchSessionLeader(
  team: Team,
  sessions: SummaryLeader[] | null | undefined,
): SummaryLeader | undefined {
  if (!sessions || sessions.length === 0) return undefined;
  const ownerSessionId = team.config?.owner_session_id as string | undefined;
  return sessions.find((l) => {
    if (!l.session_id) return false;
    if (ownerSessionId) return l.session_id === ownerSessionId;
    return team.name === `session-${l.session_id.slice(0, 8)}`;
  });
}

/** session 容器队主标题：匹配到的会话有宿主自己的标题就显示标题，没有就显示它的会话名
 *  （CEO-<英文名> 等）；``title`` 是别处读到的同一会话的标题（历史行的 session-runs），
 *  匹配不到会话时用它。session-<sid8> 技术名降为小号淡色副标题（与 TeamDisplayName 的
 *  workflow 主标题降级规则一致）。两样都没有时退化显示原始队名。 */
export function SessionTeamDisplayName({
  team,
  sessions,
  title,
}: {
  team: Team;
  sessions: SummaryLeader[] | null | undefined;
  title?: string | null;
}) {
  const leader = matchSessionLeader(team, sessions);
  const label = leader?.title?.trim() || title?.trim() || leader?.name;
  if (!label) return <>{team.name}</>;
  return (
    <span className="inline-flex flex-col leading-tight">
      <span className="line-clamp-2 break-words" title={label}>{label}</span>
      <span
        className="font-mono text-[10px] font-normal text-muted-foreground/60"
        title={team.name}
      >
        {team.name}
      </span>
    </span>
  );
}

/** workflow 团队 → wf_id（兜底队 workflow-session-* 无对应 run，返回 undefined） */
export function teamWfId(team: Team): string | undefined {
  return (
    (team.config?.workflow_run_id as string | undefined) ??
    (team.name.startsWith('workflow-') && !team.name.startsWith('workflow-session-')
      ? team.name.replace(/^workflow-/, '')
      : undefined)
  );
}

/** The session a container team belongs to: its owner stamp, else the matched leader's session. */
export function teamSessionId(team: Team, sessions: SummaryLeader[] | null | undefined): string | undefined {
  const owner = team.config?.owner_session_id;
  if (typeof owner === 'string' && owner) return owner;
  return matchSessionLeader(team, sessions)?.session_id || undefined;
}
