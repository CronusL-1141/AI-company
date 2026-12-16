import { Link, useSearchParams } from 'react-router-dom';
import { useProjects } from '@/api/projects';
import { UNASSIGNED } from '@/api/usageSeries';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { UsageOverview } from '@/components/usage-overview/UsageOverview';
import { useT } from '@/i18n';

const ALL = 'all';

/**
 * /usage/overview: usage over time, overall or for one project. The project is in the
 * address, so a reload or a shared link keeps it. Not in the sidebar: Token Attribution
 * and every project's usage tab lead here.
 */
export function UsageOverviewPage() {
  const t = useT();
  const [search, setSearch] = useSearchParams();
  const { data } = useProjects();
  const project = search.get('project') ?? '';
  const choose = (value: string | null) => setSearch(
    (previous) => {
      const next = new URLSearchParams(previous);
      if (value && value !== ALL) next.set('project', value);
      else next.delete('project');
      return next;
    },
    { replace: true },
  );
  const projects = data?.data ?? [];
  const listed = project === '' || project === UNASSIGNED || projects.some(({ id }) => id === project);
  return (
    <UsageOverview
      project={project}
      heading={(
        <>
          <h1 className="text-2xl font-semibold">{t.usageOverview.title}</h1>
          <p className="text-sm text-muted-foreground">
            {t.usageOverview.subtitle} <Link to="/usage" className="text-primary underline underline-offset-2">{t.usageOverview.attributionLink}</Link>
          </p>
        </>
      )}
      controls={(
        <Select value={project || ALL} onValueChange={choose}>
          <SelectTrigger className="w-48" aria-label={t.usageOverview.scopeLabel}><SelectValue /></SelectTrigger>
          <SelectContent>
            <SelectItem value={ALL}>{t.common.allProjects}</SelectItem>
            {projects.map(({ id, name }) => <SelectItem key={id} value={id}>{name}</SelectItem>)}
            <SelectItem value={UNASSIGNED}>{t.usageOverview.unassigned}</SelectItem>
            {data && !listed && <SelectItem value={project}>{t.usageOverview.deletedProject(project.slice(0, 8))}</SelectItem>}
          </SelectContent>
        </Select>
      )}
    />
  );
}
