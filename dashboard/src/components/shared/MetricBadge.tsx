import { cn } from '@/lib/utils';
import { useT } from '@/i18n';

/** The metrics a page shows as a bare number: both say how full a context was, neither what was consumed. */
type BadgedMetric = 'ctx_last' | 'ctx_watermark';

/**
 * 口径徽标 —— 挂在水位类 token 数值旁边（归因设计 §4.4）。
 *
 * 本库同时存在三个正交口径，实测差 5~25 倍。这里标的两个是上下文水位，不是消耗量
 * （usage_sum），"看着都是 token 数、于是放在一起比"会比错。两者必须一眼可分：
 * 不同底色 + 不同文字，不能只靠 tooltip。文字写给人读的短名，不露字段名。
 */
export interface MetricBadgeProps {
  metric: BadgedMetric;
  className?: string;
  /** 紧凑模式：嵌在既有页面的数值旁边时用，只占一个小角标 */
  compact?: boolean;
}

const STYLES: Record<BadgedMetric, string> = {
  // ctx_last = 瞬时水位快照，不是消耗量。琥珀色是刻意的"看清楚这不是同一回事"
  ctx_last:
    'border-warning-line bg-warning-soft text-warning-ink',
  // ctx_watermark = 复用治理域
  ctx_watermark:
    'border-info-line bg-info-soft text-info-ink',
};

export function MetricBadge({ metric, className, compact = false }: MetricBadgeProps) {
  const text = useT().metricBadge;
  const { name, short, what } = {
    ctx_last: { name: text.ctxLast, short: text.ctxLastShort, what: text.ctxLastWhat },
    ctx_watermark: { name: text.ctxWatermark, short: text.ctxWatermarkShort, what: text.ctxWatermarkWhat },
  }[metric];

  return (
    <span
      className={cn(
        'inline-flex w-fit shrink-0 items-center rounded border font-medium whitespace-nowrap',
        compact ? 'px-1 py-0 text-[10px] leading-4' : 'px-1.5 py-0.5 text-[11px] leading-4',
        STYLES[metric],
        className,
      )}
      title={`${name} — ${what}`}
      aria-label={`${name}: ${what}`}
    >
      {short}
    </span>
  );
}
