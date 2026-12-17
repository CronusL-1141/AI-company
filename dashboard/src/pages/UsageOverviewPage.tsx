import { useSearchParams } from 'react-router-dom';
import { useProjects } from '@/api/projects';
import { useUsageImports, type UsageImportItem } from '@/api/usageTransfer';
import { UNASSIGNED } from '@/api/usageSeries';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { UsageOverview } from '@/components/usage-overview/UsageOverview';
import { ImportedComputers } from '@/components/usage-overview/ImportedComputers';
import { UsageTransferControls } from '@/components/usage-overview/UsageTransferControls';
import { TransferFeedback, transferReason } from '@/components/usage-overview/TransferFeedback';
import { withParam } from '@/lib/searchParams';
import { importedProjectNames } from '@/lib/usageProjects';
import { useT } from '@/i18n';

const ALL = 'all';

/**
 * /usage/overview: usage over time, overall or for one project. The project is in the
 * address, so a reload or a shared link keeps it; the picker and the rows of the usage by
 * project choose it.
 */
export function UsageOverviewPage() {
  const t = useT();
  const [search, setSearch] = useSearchParams();
  const { data } = useProjects();
  const { data: imports, error, isPending: importsLoading } = useUsageImports();
  const text = t.usageOverview.transfer;
  const project = search.get('project') ?? '';
  const choose = (key: string) => setSearch(withParam('project', key), { replace: true });
  // Going into a project from its row is a step of its own: Back returns to all of them.
  const enter = (key: string) => setSearch(withParam('project', key));
  const projects = data?.data ?? [];
  const knownProjects = new Map([
    ...projects.map(({ id, name }) => [id, name] as const),
    ...importedProjectNames(imports ?? [], text),
  ]);
  const listed = project === '' || project === UNASSIGNED || knownProjects.has(project);
  const currentProjectChanged = (previous: UsageImportItem, next: UsageImportItem | null) => {
    const selected = previous.projects.find(({ scope_id, project_id }) => scope_id === project && project_id === null);
    if (!selected) return;
    if (next === null) choose('');
    else {
      const newScope = next.projects.find(({ id }) => id === selected.id)?.scope_id;
      if (newScope && newScope !== project) choose(newScope);
    }
  };
  return (
    <UsageOverview
      project={project}
      onProject={enter}
      heading={(
        <>
          <h1 className="text-2xl font-semibold">{t.usageOverview.title}</h1>
          <p className="text-sm text-muted-foreground">{t.usageOverview.subtitle(t.usageOverview.amountBasis)}</p>
        </>
      )}
      controls={(
        <Select value={project || ALL} onValueChange={(value) => choose(value === ALL ? '' : value ?? '')}>
          <SelectTrigger className="w-48 max-w-full" aria-label={t.usageOverview.scopeLabel}><SelectValue /></SelectTrigger>
          <SelectContent>
            <SelectItem value={ALL}>{t.common.allProjects}</SelectItem>
            {[...knownProjects].map(([id, name]) => <SelectItem key={id} value={id}>{name}</SelectItem>)}
            <SelectItem value={UNASSIGNED}>{t.usageOverview.unassigned}</SelectItem>
            {!listed && <SelectItem value={project}>
              {data && !importsLoading ? t.usageOverview.deletedProject(project.slice(0, 8)) : t.common.loading}
            </SelectItem>}
          </SelectContent>
        </Select>
      )}
      beforeCharts={(
        <>
          <UsageTransferControls />
          {error && <TransferFeedback notice={{ text: text.listFailed(transferReason(error, t)), failed: true }} />}
        </>
      )}
      afterCharts={<ImportedComputers computers={imports ?? []} projects={projects} onChange={currentProjectChanged} />}
    />
  );
}
