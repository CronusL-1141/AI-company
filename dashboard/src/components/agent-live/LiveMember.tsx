import { Bot } from '@/components/desk/Bot';
import { ContextWatermarkText } from '@/components/shared/ContextWatermarkBar';
import { LiveIndicator } from '@/components/shared/LiveIndicator';
import { RelativeTime } from '@/components/shared/RelativeTime';
import type { TeamOverviewAgent } from '@/api/teamOverview';
import { useT, type Translations } from '@/i18n';
import { agentKindLabel, readableAgentName } from '@/lib/agentPresentation';
import { cn } from '@/lib/utils';
import { memberStatus, stepWords } from './liveModel';

function StatusMark({ agent, t }: { agent: TeamOverviewAgent; t: Translations }) {
  const status = memberStatus(agent);
  if (status === 'busy') return <LiveIndicator />;
  if (status === 'waiting') return <span className="d-tag warn">{t.agentStatus.waitingLong}</span>;
  return <span className="d-tag mute">{t.agentStatus.offline}</span>;
}

/**
 * One member: who, what it is on (its task, else what it was sent to do), its latest step and how
 * long ago; its kind and role on hover.
 */
export function LiveMember({ agent }: { agent: TeamOverviewAgent }) {
  const t = useT();
  const l = t.agentLive;
  const busy = memberStatus(agent) === 'busy';
  const on = agent.current_task || agent.dispatch_title;
  const step = agent.last_step;
  const words = step ? stepWords(step, t.desk.doing) : null;
  return (
    <div className={cn('d-member', busy && 'busy')} title={`${agentKindLabel(agent, l.harnessUnknown)} · ${l.roleTemplate} ${agent.role}\n${agent.name}`}>
      <Bot harness={agent.harness} mood={busy ? 'open' : 'shut'} />
      <div>
        <span className="name">
          <strong className="cut">{readableAgentName(agent, l.sessionLeader, l.unnamedAgent)}</strong>
          <StatusMark agent={agent} t={t} />
        </span>
        {on && <small className="cut" title={on}>{on}</small>}
        {step && words && (
          // How long ago stays in view; what it acted on gives way first, a long tool name next (pages.css .d-step).
          <small className="d-step" title={`${words.doing} ${step.target}`}>
            <span className="cut tool">{words.doing}</span>
            <span className="cut target">{words.target}</span>
            <span>· <RelativeTime date={step.at} /></span>
          </small>
        )}
        {!on && !step && <small className="cut italic">{l.cardNoTask}</small>}
        <small className="d-meta num">
          <span>{agent.role}</span>
          {/* The step says when it moved last; without one, the member's own last activity does. */}
          {!step && <span>{agent.last_active_at ? <RelativeTime date={agent.last_active_at} /> : l.cardNeverActive}</span>}
          <ContextWatermarkText watermark={agent} named />
        </small>
      </div>
    </div>
  );
}
