import type { ReactNode } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { wallHref } from '@/components/tasks/wallAddress';
import { useT } from '@/i18n';
import { Figures, type FigureCounts } from './Figures';

/** A project's four figures, each opening that slice of its task wall (the finished one: its finished tasks). */
export function FiguresToWall({ projectId, counts }: { projectId: string; counts: FigureCounts }) {
  const navigate = useNavigate();
  return <Figures counts={counts} onPick={(key) => navigate(wallHref(projectId, key))} />;
}

/**
 * A line of a project's facts that ends in the way to its task board, named as the board's page is.
 * The facts wrap among themselves and the way keeps the end of the first line; with no facts read
 * the way still shows.
 */
export function FactsToWall({ projectId, children }: { projectId: string; children?: ReactNode }) {
  const t = useT();
  return (
    <p className="d-meta num d-to-wall">
      <span>{children}</span>
      <Link to={wallHref(projectId)}>{t.nav.tasks}</Link>
    </p>
  );
}
