import { useState, useMemo } from 'react';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Badge } from '@/components/ui/badge';
import { Skeleton } from '@/components/ui/skeleton';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { useFailureEvents } from '@/api/events';
import { useProjects } from '@/api/projects';
import type { Event } from '@/types';
import { AlertTriangle, FolderOpen, Shield, Zap, TrendingDown, CheckCircle2, XCircle } from 'lucide-react';
import { useT } from '@/i18n';
import { formatDateTime, serverTimeMs } from '@/lib/datetime';
import { categoryTag, OTHER_TAG } from '@/lib/seriesColours';

// Failure alchemy categories
type FailureCategory = 'antibody' | 'vaccine' | 'catalyst' | 'unknown';

// Each category keeps one series colour: the icon and the bar in it, the tag tinted by it.
const CATEGORY_STYLE: Record<FailureCategory, { icon: React.ElementType; mark: string; tag: string; bar: string }> = {
  antibody: { icon: Shield, mark: 'text-series-1', tag: categoryTag(1), bar: 'bg-series-1' },
  vaccine: { icon: Zap, mark: 'text-series-4', tag: categoryTag(4), bar: 'bg-series-4' },
  catalyst: { icon: TrendingDown, mark: 'text-series-7', tag: categoryTag(7), bar: 'bg-series-7' },
  unknown: { icon: AlertTriangle, mark: 'text-muted-foreground', tag: OTHER_TAG, bar: 'bg-muted-foreground' },
};

function useCategoryLabels(): Record<FailureCategory, string> {
  const t = useT();
  return {
    antibody: t.failures.catAntibody,
    vaccine: t.failures.catVaccine,
    catalyst: t.failures.catCatalyst,
    unknown: t.failures.catUnknown,
  };
}

interface FailureRecord {
  id: string;
  task_title?: string;
  root_cause?: string;
  fix_plan?: string;
  category: FailureCategory;
  agent_template?: string;
  timestamp: string;
  source: string;
  raw: Event;
}

function extractFailures(events: Event[]): FailureRecord[] {
  return events.map((evt): FailureRecord => {
    const d = evt.data || {};
    const category = (d.category as FailureCategory) || 'unknown';
    return {
      id: evt.id,
      task_title: (d.task_title as string) || (d.title as string) || (d.task as string) || '',
      root_cause: (d.root_cause as string) || (d.reason as string) || (d.error as string) || '',
      fix_plan: (d.fix_plan as string) || (d.solution as string)
        || (Array.isArray(d.artifacts) ? d.artifacts.filter((value) => typeof value === 'string').join(', ') : ''),
      category: ['antibody', 'vaccine', 'catalyst'].includes(category) ? category as FailureCategory : 'unknown',
      agent_template: (d.agent_template as string) || (d.agent as string) || '',
      timestamp: evt.timestamp,
      source: evt.source,
      raw: evt,
    };
  });
}

function StatCard({
  title,
  value,
  icon: Icon,
  color,
  loading,
}: {
  title: string;
  value: number | string;
  icon: React.ElementType;
  color: string;
  loading?: boolean;
}) {
  return (
    <Card>
      <CardHeader className="flex flex-row items-center justify-between pb-2">
        <CardTitle className="text-sm font-medium text-muted-foreground">{title}</CardTitle>
        <Icon className={`h-4 w-4 ${color}`} />
      </CardHeader>
      <CardContent>
        {loading ? <Skeleton className="h-8 w-12" /> : (
          <p className="text-2xl font-bold">{value}</p>
        )}
      </CardContent>
    </Card>
  );
}

function CategoryBadge({ category }: { category: FailureCategory }) {
  const labels = useCategoryLabels();
  const style = CATEGORY_STYLE[category];
  const Icon = style.icon;
  return (
    <span className={`inline-flex items-center gap-1 px-2 py-0.5 rounded text-xs font-medium ${style.tag}`}>
      <Icon className="h-3 w-3" />
      {labels[category]}
    </span>
  );
}

export function FailuresPage() {
  const t = useT();
  const labels = useCategoryLabels();
  const [categoryFilter, setCategoryFilter] = useState<string>('all');
  const [projectFilter, setProjectFilter] = useState('__all__');

  const { data: projectsData, error: projectsError } = useProjects();
  const projects = projectsData?.data ?? [];

  const apiProjectId = projectFilter === '__all__' ? undefined : projectFilter;

  const { data: eventsData, isLoading, error: eventsError } = useFailureEvents(apiProjectId);
  const error = eventsError ?? projectsError;
  const allEvents = useMemo(() => {
    return [...(eventsData ?? [])].sort(
      (x, y) => serverTimeMs(y.timestamp) - serverTimeMs(x.timestamp),
    );
  }, [eventsData]);

  const failures = useMemo(() => extractFailures(allEvents), [allEvents]);

  const filtered = useMemo(() => {
    if (categoryFilter === 'all') return failures;
    return failures.filter((f) => f.category === categoryFilter);
  }, [failures, categoryFilter]);

  // Stats
  const totalCount = failures.length;
  const byCat = useMemo(() => {
    const counts: Record<FailureCategory, number> = { antibody: 0, vaccine: 0, catalyst: 0, unknown: 0 };
    failures.forEach((f) => { counts[f.category] = (counts[f.category] || 0) + 1; });
    return counts;
  }, [failures]);

  // Top root causes
  const topCauses = useMemo(() => {
    const causeMap: Record<string, number> = {};
    failures.forEach((f) => {
      if (f.root_cause && f.root_cause !== '') {
        const key = f.root_cause.slice(0, 60);
        causeMap[key] = (causeMap[key] || 0) + 1;
      }
    });
    return Object.entries(causeMap)
      .sort((a, b) => b[1] - a[1])
      .slice(0, 5);
  }, [failures]);

  if (error) {
    return <p role="alert" className="text-sm text-destructive-ink">{t.common.loadFailed(error.message)}</p>;
  }

  return (
    <div className="space-y-6">
      <div className="flex items-start justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold flex items-center gap-2">
            <AlertTriangle className="h-6 w-6 text-destructive-ink" />
            {t.failures.title}
          </h1>
          <p className="text-sm text-muted-foreground mt-1">
            {t.failures.subtitle}
          </p>
        </div>

        <Select value={projectFilter} onValueChange={(v) => setProjectFilter(v ?? '__all__')}>
          <SelectTrigger className="h-8 w-[200px] text-sm shrink-0">
            <FolderOpen className="mr-1.5 h-3.5 w-3.5" />
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="__all__">{t.common.allProjects}</SelectItem>
            {projects.map((p) => (
              <SelectItem key={p.id} value={p.id}>{p.name}</SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>

      {/* Stats row */}
      <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
        <StatCard title={t.failures.totalFailures} value={totalCount} icon={XCircle} color="text-destructive-ink" loading={isLoading} />
        <StatCard title={t.failures.antibodyRecords} value={byCat.antibody} icon={Shield} color={CATEGORY_STYLE.antibody.mark} loading={isLoading} />
        <StatCard title={t.failures.vaccineRecords} value={byCat.vaccine} icon={Zap} color={CATEGORY_STYLE.vaccine.mark} loading={isLoading} />
        <StatCard title={t.failures.catalystRecords} value={byCat.catalyst} icon={TrendingDown} color={CATEGORY_STYLE.catalyst.mark} loading={isLoading} />
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        {/* Top failure causes */}
        <Card>
          <CardHeader>
            <CardTitle className="text-base">{t.failures.topCauses}</CardTitle>
          </CardHeader>
          <CardContent className="space-y-2">
            {isLoading ? (
              Array.from({ length: 3 }).map((_, i) => <Skeleton key={i} className="h-6 w-full" />)
            ) : topCauses.length === 0 ? (
              <p className="text-sm text-muted-foreground">{t.common.noData}</p>
            ) : (
              topCauses.map(([cause, count]) => (
                <div key={cause} className="flex items-center justify-between gap-2">
                  <span className="text-xs text-muted-foreground truncate flex-1" title={cause}>
                    {cause}
                  </span>
                  <Badge variant="secondary" className="shrink-0">{count}</Badge>
                </div>
              ))
            )}
          </CardContent>
        </Card>

        {/* Category distribution */}
        <Card>
          <CardHeader>
            <CardTitle className="text-base">{t.failures.categoryDistribution}</CardTitle>
          </CardHeader>
          <CardContent className="space-y-3">
            {isLoading ? (
              Array.from({ length: 4 }).map((_, i) => <Skeleton key={i} className="h-6 w-full" />)
            ) : (
              (Object.keys(CATEGORY_STYLE) as FailureCategory[]).map((cat) => {
                const count = byCat[cat];
                const pct = totalCount > 0 ? Math.round((count / totalCount) * 100) : 0;
                const cfg = CATEGORY_STYLE[cat];
                const Icon = cfg.icon;
                return (
                  <div key={cat} className="space-y-1">
                    <div className="flex items-center justify-between text-xs">
                      <span className="flex items-center gap-1">
                        <Icon className={`h-3 w-3 ${cfg.mark}`} />
                        {labels[cat]}
                      </span>
                      <span className="text-muted-foreground">{count} ({pct}%)</span>
                    </div>
                    <div className="w-full h-1.5 bg-muted rounded-full overflow-hidden">
                      <div
                        className={`h-full rounded-full transition-all ${cfg.bar}`}
                        style={{ width: `${pct}%` }}
                      />
                    </div>
                  </div>
                );
              })
            )}
          </CardContent>
        </Card>

        {/* Summary */}
        <Card>
          <CardHeader>
            <CardTitle className="text-base">{t.failures.learningConversion}</CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            {isLoading ? (
              <Skeleton className="h-20 w-full" />
            ) : (
              <>
                <div className="text-center py-2">
                  <p className="text-3xl font-bold text-success-ink">
                    {totalCount > 0 ? `${Math.round(((byCat.antibody + byCat.vaccine) / totalCount) * 100)}%` : '-'}
                  </p>
                  <p className="text-xs text-muted-foreground mt-1">{t.failures.convertedToAssets}</p>
                </div>
                <div className="text-xs text-muted-foreground space-y-1">
                  <p>{t.failures.antibodyDesc}</p>
                  <p>{t.failures.vaccineDesc}</p>
                  <p>{t.failures.catalystDesc}</p>
                </div>
              </>
            )}
          </CardContent>
        </Card>
      </div>

      {/* Failure list */}
      <Card>
        <CardHeader className="flex flex-row items-center justify-between">
          <CardTitle className="text-base">{t.failures.failureList}</CardTitle>
          <Select value={categoryFilter} onValueChange={(v) => setCategoryFilter(v ?? 'all')}>
            <SelectTrigger className="w-36">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="all">{t.failures.allCategories}</SelectItem>
              {(Object.keys(CATEGORY_STYLE) as FailureCategory[]).map((cat) => (
                <SelectItem key={cat} value={cat}>{labels[cat]}</SelectItem>
              ))}
            </SelectContent>
          </Select>
        </CardHeader>
        <CardContent className="p-0">
          {isLoading ? (
            <div className="p-6 space-y-3">
              {Array.from({ length: 4 }).map((_, i) => <Skeleton key={i} className="h-12 w-full" />)}
            </div>
          ) : filtered.length === 0 ? (
            <div className="py-12 text-center text-muted-foreground">
              <CheckCircle2 className="h-8 w-8 mx-auto mb-3 opacity-40 text-success-ink" />
              <p>{t.failures.noFailures}</p>
            </div>
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>{t.failures.colTask}</TableHead>
                  <TableHead>{t.failures.colCategory}</TableHead>
                  <TableHead>{t.failures.colRootCause}</TableHead>
                  <TableHead>{t.failures.colFixPlan}</TableHead>
                  <TableHead>{t.failures.colTemplate}</TableHead>
                  <TableHead>{t.failures.colTime}</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {filtered.map((failure) => (
                  <TableRow key={failure.id}>
                    <TableCell className="max-w-[160px] truncate font-medium text-sm" title={failure.task_title}>
                      {failure.task_title}
                    </TableCell>
                    <TableCell>
                      <CategoryBadge category={failure.category} />
                    </TableCell>
                    <TableCell className="max-w-[200px] text-xs text-muted-foreground" title={failure.root_cause}>
                      <span className="line-clamp-2 whitespace-normal [overflow-wrap:anywhere]">{failure.root_cause}</span>
                    </TableCell>
                    <TableCell className="max-w-[200px] text-xs" title={failure.fix_plan}>
                      <span className="line-clamp-2 whitespace-normal [overflow-wrap:anywhere]">{failure.fix_plan || '-'}</span>
                    </TableCell>
                    <TableCell>
                      {failure.agent_template ? (
                        <Badge variant="outline" className="text-xs">{failure.agent_template}</Badge>
                      ) : (
                        <span className="text-muted-foreground text-xs">-</span>
                      )}
                    </TableCell>
                    <TableCell className="text-xs text-muted-foreground whitespace-nowrap">
                      {formatDateTime(failure.timestamp, {
                        month: '2-digit',
                        day: '2-digit',
                        hour: '2-digit',
                        minute: '2-digit',
                      })}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
