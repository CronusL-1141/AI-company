import { useLocation, useMatch } from 'react-router-dom';
import { GlobalSearch } from '@/components/layout/GlobalSearch';
import { NodeFilter } from '@/components/sync/NodeFilter';
import { useT, type Translations } from '@/i18n';
import { cn } from '@/lib/utils';

type NavTitles = Translations['nav'];

// Every routed page, longest prefix first: detail pages take their section's title.
const TITLE_KEYS: Array<[string, Exclude<keyof NavTitles, 'label'>]> = [
  // Two faces of one page, told apart by the switch on it.
  ['/usage/accounts', 'usage'],
  ['/usage/overview', 'usage'],
  ['/agent-live', 'agentLive'],
  ['/projects', 'projects'],
  // A session's lanes are reached from its project (no global entry, by design).
  ['/sessions', 'projects'],
  ['/tasks', 'tasks'],
  ['/events', 'events'],
  ['/meetings', 'meetings'],
  ['/analytics', 'analytics'],
  ['/agents', 'agents'],
  ['/briefings', 'briefings'],
  ['/reports', 'reports'],
  ['/workflows', 'workflows'],
  ['/pipelines', 'workflows'],
  ['/failures', 'failures'],
  ['/prompts', 'prompts'],
  ['/ecosystem', 'ecosystem'],
  ['/assets', 'workflowAssets'],
  ['/settings', 'settings'],
];

/** Header title for a path: the matching section, else the overview. */
export function pageTitle(pathname: string, nav: NavTitles): string {
  const match = TITLE_KEYS.find(([prefix]) => pathname === prefix || pathname.startsWith(`${prefix}/`));
  return match ? nav[match[1]] : nav.overview;
}

export function Header() {
  const location = useLocation();
  const t = useT();
  const title = pageTitle(location.pathname, t.nav);
  const projectDetail = useMatch('/projects/:projectId');
  const usageView = location.pathname === '/usage/overview'
    || (projectDetail !== null && new URLSearchParams(location.search).get('tab') === 'usage');

  return (
    <header className={cn('d-top', usageView && 'flex-wrap')}>
      <h1>{title}</h1>
      <NodeFilter usageView={usageView} />
      <GlobalSearch />
    </header>
  );
}
