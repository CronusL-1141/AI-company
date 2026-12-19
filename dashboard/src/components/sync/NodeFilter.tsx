import { lazy, Suspense } from 'react';
import { useSyncNodes } from '@/api/sync';
import { EVERY_NODE, nodeChoices, nodeName, severalNodes } from '@/lib/nodes';
import { useNodeFilter } from '@/stores/nodeFilter';
import { useT } from '@/i18n';

const NodeSelect = lazy(() => import('./NodeSelect').then(({ NodeSelect: picker }) => ({ default: picker })));

/** Header control: which machine's sessions the session views show, where machines sync. */
export function NodeFilter() {
  const { data: nodes } = useSyncNodes();
  const { node, setNode } = useNodeFilter();
  const t = useT();
  if (!severalNodes(nodes)) return null;
  const name = (choice: string) => (choice === '*' ? t.sync.everyNode : nodeName(choice, nodes, t));
  return (
    <div className="text-xs">
      <Suspense fallback={null}>
        <NodeSelect value={node ?? '*'} choices={nodeChoices(nodes)} name={name} label={t.sync.nodeFilter}
          onChoose={(value) => setNode(value === '*' || value === null ? EVERY_NODE : value)} />
      </Suspense>
    </div>
  );
}

/** On an edge, a link to the center's dashboard, which holds what every machine recorded. */
export function CenterLink() {
  const { data: nodes } = useSyncNodes();
  const t = useT();
  if (nodes?.role !== 'edge' || !nodes.center_url) return null;
  return (
    <a className="text-xs text-primary underline-offset-2 hover:underline" href={nodes.center_url}
      title={t.sync.centerViewHint} target="_blank" rel="noreferrer">
      {t.sync.centerView}
    </a>
  );
}
