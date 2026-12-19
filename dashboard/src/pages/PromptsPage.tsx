import { useMemo } from 'react';
import { Skeleton } from '@/components/ui/skeleton';
import { Tally } from '@/components/desk/Tally';
import { usePromptEffectiveness, type PromptEffectiveness } from '@/api/promptRegistry';
import { useT, type Translations } from '@/i18n';
import { cn } from '@/lib/utils';

type Texts = Translations['prompts'];

function rateTone(rate: number): string {
  if (rate >= 80) return 'text-success-ink';
  if (rate >= 60) return 'text-warning-ink';
  return 'text-destructive-ink';
}

/** One template: its name, then what its runs came to; every failure reason in the hover. */
function TemplateRow({ row, t }: { row: PromptEffectiveness; t: Texts }) {
  const reasons = row.top_failure_reasons ?? [];
  return (
    <li className="d-list-item">
      <strong className="cut" title={row.template_name}>{row.template_name}</strong>
      <p className="d-meta num text-xs">
        <span>{t.activities(row.total_activities)}</span>
        {row.success_rate_pct !== null && (
          <span className={cn('font-semibold', rateTone(row.success_rate_pct))}>{t.successRate(row.success_rate_pct)}</span>
        )}
        {row.avg_duration_ms !== null && <span>{t.avgDuration((row.avg_duration_ms / 1000).toFixed(1))}</span>}
        {row.failure_lesson_count > 0 && <span>{t.failureLessons(row.failure_lesson_count)}</span>}
      </p>
      {reasons.length > 0 && (
        <p className="sub cut" title={reasons.join('\n')}>{t.topFailure(reasons[0], reasons.length)}</p>
      )}
    </li>
  );
}

/** /prompts: how each agent template's runs went, the most used first. */
export function PromptsPage() {
  const all = useT();
  const t = all.prompts;
  const { data, isLoading, error } = usePromptEffectiveness();
  const rows = useMemo(
    () => (data?.effectiveness ?? []).slice().sort((a, b) => b.total_activities - a.total_activities),
    [data],
  );
  const rated = rows.filter((row) => row.success_rate_pct !== null);
  const avgRate = rated.length
    ? Math.round((rated.reduce((sum, row) => sum + (row.success_rate_pct ?? 0), 0) / rated.length) * 10) / 10
    : null;
  const read = Boolean(data) && rows.length > 0;

  if (error) return <p role="alert" className="d-trouble inline">{all.common.loadFailed(error.message)}</p>;
  return (
    <div className="d-page">
      <section className="d-panel" aria-label={t.figures}>
        <Tally items={[
          { key: 'templates', label: t.trackedTemplates, value: read ? rows.length : null },
          { key: 'activities', label: t.totalUsage, value: read ? rows.reduce((sum, row) => sum + row.total_activities, 0) : null },
          { key: 'rate', label: t.avgSuccessRate, value: avgRate === null ? null : `${avgRate}%` },
        ]} />
      </section>
      <section className="d-panel" aria-labelledby="prompt-templates">
        <h2 id="prompt-templates" className="d-head">{t.templateList}</h2>
        {isLoading && <div className="d-rows">{[0, 1, 2].map((n) => <Skeleton key={n} className="h-10 w-full" />)}</div>}
        {!isLoading && rows.length === 0 && <p className="d-none">{t.noTemplates}</p>}
        {rows.length > 0 && <ul className="d-list">{rows.map((row) => <TemplateRow key={row.template_name} row={row} t={t} />)}</ul>}
      </section>
    </div>
  );
}
