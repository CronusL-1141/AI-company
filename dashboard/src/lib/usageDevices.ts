import type { UsageImportItem } from '@/api/usageTransfer';
import type { Translations } from '@/i18n';
import { nodeChoices, nodeName, severalNodes, type SyncNodes } from './nodes';

const IMPORT_PREFIX = 'import:';

export function importOrigin(computerId: string) {
  return IMPORT_PREFIX + computerId;
}

export function hasUsageDeviceFilter(nodes: SyncNodes | undefined, imports: readonly UsageImportItem[]) {
  return severalNodes(nodes) || imports.length > 0;
}

export function usageDeviceChoices(nodes: SyncNodes | undefined, imports: readonly UsageImportItem[]) {
  const synced = nodeChoices(nodes);
  return [...(synced.length ? synced : ['']), ...imports.map(({ computer_id }) => importOrigin(computer_id))];
}

export function usageDeviceName(origin: string, nodes: SyncNodes | undefined, imports: readonly UsageImportItem[], t: Translations) {
  if (!origin.startsWith(IMPORT_PREFIX)) return nodeName(origin, nodes, t);
  return imports.find(({ computer_id }) => importOrigin(computer_id) === origin)?.name ?? t.sync.unknownDevice;
}

/** A usage-only selection never filters session pages. A removed import goes back to every device. */
export function usageDeviceScope(node: string | null, usageNode: string | null, imports: readonly UsageImportItem[] | undefined) {
  if (usageNode === null) return node;
  if (!imports) return usageNode;
  if (!usageNode.startsWith(IMPORT_PREFIX)) return imports.length > 0 ? usageNode : null;
  return imports.some(({ computer_id }) => importOrigin(computer_id) === usageNode) ? usageNode : null;
}

export function isUsageOnlySelection(choice: string | null, nodes: SyncNodes | undefined) {
  return choice !== null && (choice.startsWith(IMPORT_PREFIX) || !severalNodes(nodes));
}
