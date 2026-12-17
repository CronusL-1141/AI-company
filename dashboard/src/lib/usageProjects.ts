import type { UsageImportItem } from '@/api/usageTransfer';
import type { Translations } from '@/i18n';

/** The picker and charts use the server's current scope for each separate imported project. */
export function importedProjectNames(computers: UsageImportItem[], text: Translations['usageOverview']['transfer']) {
  const names = new Map<string, string>();
  for (const computer of computers) {
    for (const project of computer.projects) {
      if (project.project_id === null) names.set(project.scope_id, text.importedProject(project.name, computer.name));
    }
  }
  return names;
}
