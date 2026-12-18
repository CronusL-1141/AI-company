import type { ElementType } from 'react';
import {
  Activity, AlertTriangle, Archive, BarChart3, Bell, BookOpen, Boxes, ChartNoAxesColumn, Coins, Cpu, FileCode2,
  Folder, LayoutDashboard, ListTodo, MessageSquare, Settings, Workflow,
} from 'lucide-react';
import type { Translations } from '@/i18n';

type NavTitle = Exclude<keyof Translations['nav'], 'label'>;
type DeskTitle = keyof Translations['desk']['nav'];

export interface NavItem {
  path: string;
  icon: ElementType;
  /** The rail's own short name; else the page's title. */
  short?: DeskTitle;
  title: NavTitle;
}

/** What the rail always shows. */
export const MAIN_NAV: NavItem[] = [
  { path: '/', icon: LayoutDashboard, short: 'overview', title: 'overview' },
  { path: '/tasks', icon: ListTodo, short: 'tasks', title: 'tasks' },
  { path: '/projects', icon: Folder, short: 'projects', title: 'projects' },
  { path: '/reports', icon: BookOpen, short: 'reports', title: 'reports' },
  { path: '/usage/overview', icon: ChartNoAxesColumn, short: 'usage', title: 'usageOverview' },
];

/** Behind "more": every other page keeps its address. */
export const MORE_NAV: NavItem[] = [
  { path: '/events', icon: Activity, title: 'events' },
  { path: '/meetings', icon: MessageSquare, title: 'meetings' },
  { path: '/analytics', icon: BarChart3, title: 'analytics' },
  { path: '/agents', icon: Cpu, title: 'agents' },
  { path: '/agent-live', icon: Activity, title: 'agentLive' },
  { path: '/briefings', icon: Bell, title: 'briefings' },
  // pipeline 已整域退役（2026-07）：/pipelines 只留重定向，旧书签不断链。
  { path: '/workflows', icon: Workflow, title: 'workflows' },
  { path: '/failures', icon: AlertTriangle, title: 'failures' },
  { path: '/prompts', icon: FileCode2, title: 'prompts' },
  { path: '/ecosystem', icon: Boxes, title: 'ecosystem' },
  { path: '/assets', icon: Archive, title: 'workflowAssets' },
  { path: '/usage/accounts', icon: Coins, title: 'accountUsage' },
];

export const SETTINGS_NAV: NavItem = { path: '/settings', icon: Settings, title: 'settings' };

/** Whether ``pathname`` is the item's page or one under it. */
export function isAt(item: NavItem, pathname: string): boolean {
  return item.path === '/' ? pathname === '/' : pathname === item.path || pathname.startsWith(`${item.path}/`);
}

export function navLabel(item: NavItem, t: Translations): string {
  return item.short ? t.desk.nav[item.short] : t.nav[item.title];
}
