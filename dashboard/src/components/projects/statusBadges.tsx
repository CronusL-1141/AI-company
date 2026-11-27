import { Badge } from '@/components/ui/badge';
import { AgentStateBadge } from '@/components/workflows/AgentStateBadge';
import { useT } from '@/i18n';

/* ── Status Badges ── */

/** offline 的语义随语境而变（用户 2026-08-04 实测误读）：
 *  - context='member'：团队成员收工退出后 agents.status 落回 offline，是正常终态
 *    （agents 行刻意禁删，留作审计与 token 归因），显示"已收工"+中性徽章；
 *  - 默认（Leader 行等）：offline 指该 CC 会话已结束，沿用全局 offline 文案。
 *  两处都不再用 destructive——红色徽章会被读成"掉线/异常"。 */
export function AgentStatusBadge({
  status,
  context = 'default',
}: {
  status: string;
  context?: 'default' | 'member';
}) {
  const t = useT();
  const s = status.toLowerCase();
  if (s === 'error') return <AgentStateBadge state="error" />;
  const variant = s === 'busy' ? 'default' : s === 'waiting' ? 'secondary' : 'outline';
  const offlineLabel = context === 'member' ? t.agentStatus.finished : t.agentStatus.offline;
  const label = s === 'busy' ? t.agentStatus.busy : s === 'waiting' ? t.agentStatus.waiting : s === 'offline' ? offlineLabel : s === 'done' ? t.agentStatus.done : status;
  const className = s === 'done'
    ? 'border-emerald-500/40 text-emerald-700 bg-emerald-500/10 dark:text-emerald-300'
    : s === 'offline'
      ? 'text-muted-foreground'
      : undefined;
  return <Badge variant={variant} className={className}>{label}</Badge>;
}

export function TeamStatusBadge({ status }: { status: string }) {
  const t = useT();
  const s = status.toLowerCase();
  const variant = s === 'active' ? 'default' : s === 'completed' ? 'secondary' : 'outline';
  const label = s === 'active' ? t.teamStatus.active : s === 'completed' ? t.teamStatus.completed : s === 'archived' ? t.teamStatus.archived : status;
  return <Badge variant={variant}>{label}</Badge>;
}
