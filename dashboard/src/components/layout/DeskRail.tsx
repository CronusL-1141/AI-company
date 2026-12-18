import { useState } from 'react';
import { Link, useLocation } from 'react-router-dom';
import { Ellipsis } from 'lucide-react';
import { useNoticeSummary } from '@/api/notices';
import { Mark } from '@/components/desk/Bot';
import { useMinuteClock } from '@/components/desk/clock';
import { DENSE_AFTER, picked, pickFromSearch } from '@/components/desk/deskModel';
import { RunList } from '@/components/desk/RunList';
import { useCutTip } from '@/components/desk/tip';
import { useDeskOverview } from '@/components/desk/useDeskOverview';
import { useLang, useT } from '@/i18n';
import { cn } from '@/lib/utils';
import { isAt, MAIN_NAV, MORE_NAV, navLabel, SETTINGS_NAV, type NavItem } from './navigation';

function NavLink({ item, className, badge }: { item: NavItem; className?: string; badge?: number }) {
  const t = useT();
  const { pathname } = useLocation();
  const Icon = item.icon;
  return (
    <Link className={cn('d-nav-i', className)} to={item.path} aria-current={isAt(item, pathname) ? 'page' : undefined}>
      <Icon aria-hidden="true" />
      <span>{navLabel(item, t)}</span>
      {badge ? <span className="d-cnt num">{badge}</span> : null}
    </Link>
  );
}

/** Every page behind "more", the pending count on its own entry. */
function MoreNav() {
  const { data: pending } = useNoticeSummary(useLang());
  return MORE_NAV.map((item) => (
    <NavLink key={item.path} item={item} badge={item.path === '/briefings' ? pending?.total : undefined} />
  ));
}

/** "More" opens by itself on the pages behind it; it stays as the user leaves it. */
function useMoreOpen() {
  const { pathname } = useLocation();
  const inMore = MORE_NAV.some((item) => isAt(item, pathname));
  const [open, setOpen] = useState(inMore);
  const [wasInMore, setWasInMore] = useState(inMore);
  if (inMore !== wasInMore) {
    setWasInMore(inMore);
    if (inMore) setOpen(true);
  }
  return [open, setOpen] as const;
}

/** The side of every page: the pages, then who is at work in which project. */
export function DeskRail() {
  const t = useT();
  const desk = t.desk;
  const { pathname, search } = useLocation();
  const [moreOpen, setMoreOpen] = useMoreOpen();
  const overview = useDeskOverview();
  const now = useMinuteClock();
  const tip = useCutTip();
  const data = overview.data;
  const selection = pathname === '/' && data ? picked(data, pickFromSearch(new URLSearchParams(search)), false) : null;
  return (
    <aside className="d-side">
      <div className="d-brand"><Mark />AI Team OS</div>
      <nav className="d-nav" aria-label={desk.mainNav}>
        {MAIN_NAV.map((item) => <NavLink key={item.path} item={item} />)}
        <button type="button" className="d-nav-i" aria-expanded={moreOpen} onClick={() => setMoreOpen(!moreOpen)}>
          <Ellipsis aria-hidden="true" /><span>{desk.nav.more}</span>
        </button>
        {moreOpen && <div className="d-more"><MoreNav /></div>}
      </nav>
      <div
        className={cn('d-runs', (data?.sessions?.length ?? 0) > DENSE_AFTER && 'dense')}
        role="group" aria-label={desk.runs} {...tip.handlers}
      >
        {data ? <RunList overview={data} selection={selection} now={now} />
          : overview.isPending && overview.fetchStatus === 'fetching' && <div className="d-slots"><i /><i /><i /></div>}
      </div>
      <NavLink item={SETTINGS_NAV} className="d-settings" />
      {tip.card}
    </aside>
  );
}

/** On a phone: four pages at the bottom, the rest behind "more". */
export function DeskTabbar() {
  const t = useT();
  const desk = t.desk;
  const [open, setOpen] = useState(false);
  const { pathname } = useLocation();
  const [shownAt, setShownAt] = useState(pathname);
  if (shownAt !== pathname) {
    setShownAt(pathname);
    setOpen(false);
  }
  const bottom = MAIN_NAV.filter((item) => item.path !== '/reports');
  const behind = [...MAIN_NAV.filter((item) => !bottom.includes(item)), ...MORE_NAV, SETTINGS_NAV];
  return (
    <>
      <nav className="d-tabbar" aria-label={desk.mainNav}>
        {bottom.map((item) => <NavLink key={item.path} item={item} />)}
        <button
          type="button" className="d-nav-i" aria-expanded={open} onClick={() => setOpen(!open)}
          aria-current={!open && behind.some((item) => isAt(item, pathname)) ? 'page' : undefined}
        >
          <Ellipsis aria-hidden="true" /><span>{desk.nav.more}</span>
        </button>
      </nav>
      {open && <nav className="d-flyout" aria-label={desk.nav.more}>{behind.map((item) => <NavLink key={item.path} item={item} />)}</nav>}
    </>
  );
}
