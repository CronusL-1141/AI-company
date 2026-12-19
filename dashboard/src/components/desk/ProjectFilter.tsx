import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { useProjects } from '@/api/projects';
import { useT } from '@/i18n';

const ALL = '__all__';

/** Every project or one of them; `value` '' is every project. */
export function ProjectFilter({ value, onChange }: { value: string; onChange: (projectId: string) => void }) {
  const t = useT();
  const { data } = useProjects();
  const projects = data?.data ?? [];
  return (
    <Select value={value || ALL} onValueChange={(next) => onChange(!next || next === ALL ? '' : next)}>
      <SelectTrigger size="sm" aria-label={t.common.allProjects}>
        <SelectValue>{(shown: string) => (shown === ALL ? t.common.allProjects : projects.find((p) => p.id === shown)?.name ?? shown)}</SelectValue>
      </SelectTrigger>
      <SelectContent>
        <SelectItem value={ALL}>{t.common.allProjects}</SelectItem>
        {projects.map((p) => <SelectItem key={p.id} value={p.id}>{p.name}</SelectItem>)}
      </SelectContent>
    </Select>
  );
}
