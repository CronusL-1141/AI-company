import { Progress } from '@/components/ui/progress';
import { MetricBadge } from '@/components/shared/MetricBadge';
import { useT } from '@/i18n';
import type { ContextWatermark, CtxTier } from '@/types';

interface ContextWatermarkBarProps {
  /** The agent, session or lane the watermark belongs to. ctx_pct null/undefined =
   *  no watermark captured yet (nothing drawn). */
  watermark: ContextWatermark;
  className?: string;
}

// Colour per reuse tier. The API decides the tier from the token count with the
// backend's two thresholds; this file holds no threshold, only the mapping. A row
// without a tier (an older API) keeps the neutral bar.
const BAR_COLOR: Record<CtxTier, string> = {
  reuse: 'bg-success',
  small_only: 'bg-warning',
  handoff: 'bg-destructive',
};
const TEXT_COLOR: Record<CtxTier, string> = {
  reuse: 'text-muted-foreground',
  small_only: 'text-warning-ink',
  handoff: 'text-destructive-ink',
};

/**
 * The reading as a short phrase, coloured by tier, named where nothing else names it: what it
 * measures and the tokens are on hover. Nothing when unmeasured.
 */
export function ContextWatermarkText({ watermark, named = false }: { watermark: ContextWatermark; named?: boolean }) {
  const t = useT();
  const { ctx_pct: pct, ctx_tokens: tokens, ctx_tier: tier } = watermark;
  if (pct === null || pct === undefined) return null;
  const clamped = Math.min(100, Math.max(0, pct));
  const reading = tokens !== null && tokens !== undefined ? t.contextWatermark.tooltip(Math.round(clamped * 10) / 10, tokens) : '';
  return (
    <span className={tier ? TEXT_COLOR[tier] : undefined} data-ctx-tier={tier ?? undefined}
      title={[reading, t.metricBadge.ctxWatermarkWhat].filter(Boolean).join('\n')}>
      {named && `${t.contextWatermark.label} `}{clamped.toFixed(1)}%
    </span>
  );
}

/**
 * Small context-window usage bar for agent/session cards. Renders nothing
 * when no watermark has been captured yet - a missing bar means "not
 * measured", not "0%", so it must not be drawn as an empty bar.
 */
export function ContextWatermarkBar({ watermark, className }: ContextWatermarkBarProps) {
  const t = useT();
  const { ctx_pct: pct, ctx_tokens: tokens, ctx_tier: tier } = watermark;
  if (pct === null || pct === undefined) return null;
  const clamped = Math.min(100, Math.max(0, pct));
  const title =
    tokens !== null && tokens !== undefined
      ? t.contextWatermark.tooltip(Math.round(clamped * 10) / 10, tokens)
      : undefined;

  return (
    <div className={className} title={title} data-ctx-tier={tier ?? undefined}>
      <div className="flex items-center justify-between gap-1 text-[10px] text-muted-foreground">
        <span className="inline-flex items-center gap-1">
          {t.contextWatermark.label}
          {/* 口径徽标：这个数是 ctx_watermark（复用治理域），既不是用量累加也不是
              末轮上下文水位。三者互不相加，定义见后端 aiteam.types 的口径表。 */}
          <MetricBadge metric="ctx_watermark" compact />
        </span>
        <span className={tier ? TEXT_COLOR[tier] : 'text-muted-foreground'}>{clamped.toFixed(1)}%</span>
      </div>
      <Progress value={clamped} className="h-1.5" indicatorClassName={tier ? BAR_COLOR[tier] : undefined} />
    </div>
  );
}
