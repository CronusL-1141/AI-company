import { lazy, Suspense } from 'react';
import { useSyncNodes } from '@/api/sync';
import { useUsageImports } from '@/api/usageTransfer';
import { EVERY_NODE, nodeChoices, nodeName, severalNodes } from '@/lib/nodes';
import { useNodeFilter } from '@/stores/nodeFilter';
import { useT } from '@/i18n';
import { hasUsageDeviceFilter, isUsageOnlySelection, usageDeviceChoices, usageDeviceName, usageDeviceScope } from '@/lib/usageDevices';

const NodeSelect = lazy(() => import('./NodeSelect').then(({ NodeSelect: picker }) => ({ default: picker })));

/** Session views use synced nodes. Usage views also offer computers imported from files. */
export function NodeFilter({ usageView }: { usageView: boolean }) {
  const { data: nodes } = useSyncNodes();
  const { data: imports } = useUsageImports(usageView);
  const { node, usageNode, setNode, setUsageNode } = useNodeFilter();
  const t = useT();
  const computers = imports ?? [];
  const visible = usageView ? hasUsageDeviceFilter(nodes, computers) : severalNodes(nodes);
  const choices = usageView ? usageDeviceChoices(nodes, computers) : nodeChoices(nodes);
  const selected = usageView ? usageDeviceScope(node, usageNode, imports) : node;
  const name = (choice: string) => (choice === '*' ? t.sync.everyNode
    : usageView ? usageDeviceName(choice, nodes, computers, t) : nodeName(choice, nodes, t));
  const choose = (value: string | null) => {
    const choice = value === '*' || value === null ? EVERY_NODE : value;
    if (usageView && isUsageOnlySelection(choice, nodes)) setUsageNode(choice);
    else setNode(choice);
  };
  return (
    <div className="flex items-center gap-2 text-xs">
      {visible && (
        <Suspense fallback={null}>
          <NodeSelect value={selected ?? '*'} choices={choices} name={name} label={t.sync.nodeFilter} onChoose={choose} />
        </Suspense>
      )}
      {nodes?.role === 'edge' && nodes.center_url && (
        <a className="text-primary underline-offset-2 hover:underline" href={nodes.center_url}
          title={t.sync.centerViewHint} target="_blank" rel="noreferrer">
          {t.sync.centerView}
        </a>
      )}
    </div>
  );
}
