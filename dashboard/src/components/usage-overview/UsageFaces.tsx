import { NavLink } from 'react-router-dom';
import { useT } from '@/i18n';
import { cn } from '@/lib/utils';

/** The two faces of usage: by date (the overview) and by plan window (the accounts), one switch on both. */
export function UsageFaces() {
  const t = useT().usageOverview;
  const faces = [
    { to: '/usage/overview', label: t.faceByDate },
    { to: '/usage/accounts', label: t.faceByPlan },
  ];
  return (
    <nav className="d-faces" aria-label={t.facesLabel}>
      {faces.map(({ to, label }) => (
        <NavLink key={to} to={to} className={({ isActive }) => cn('d-face', isActive && 'on')}>{label}</NavLink>
      ))}
    </nav>
  );
}
