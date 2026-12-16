import { useSyncNodes } from '@/api/sync';
import { useUsageImports } from '@/api/usageTransfer';
import { EVERY_NODE, nodeChoices, nodeName, severalNodes } from '@/lib/nodes';
import { useNodeFilter } from '@/stores/nodeFilter';
import { useT } from '@/i18n';
import { cn } from '@/lib/utils';
import { hasUsageDeviceFilter, isUsageOnlySelection, usageDeviceChoices, usageDeviceName, usageDeviceScope } from '@/lib/usageDevices';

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
  const choose = (value: string) => {
    const choice = value === '*' ? EVERY_NODE : value;
    if (usageView && isUsageOnlySelection(choice, nodes)) setUsageNode(choice);
    else setNode(choice);
  };
  return (
    <div className="flex items-center gap-2 text-xs">
      {visible && (
        <label className="flex min-w-0 items-center gap-1 text-muted-foreground">
          <span className={usageView ? 'sr-only sm:not-sr-only' : undefined}>{t.sync.nodeFilter}</span>
          <select
            className={cn('rounded border bg-background px-1.5 py-0.5 text-foreground', usageView && 'max-w-36')}
            value={selected ?? '*'}
            onChange={(event) => choose(event.target.value)}
          >
            <option value="*">{t.sync.everyNode}</option>
            {choices.map((choice) => (
              <option key={choice} value={choice}>
                {usageView ? usageDeviceName(choice, nodes, computers, t) : nodeName(choice, nodes, t)}
              </option>
            ))}
          </select>
        </label>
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
