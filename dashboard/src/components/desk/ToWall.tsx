import { useNavigate } from 'react-router-dom';
import { wallHref } from '@/components/tasks/wallAddress';
import { Figures, type FigureCounts } from './Figures';

/** A project's four figures, each opening that slice of its task wall (the finished one: its finished tasks). */
export function FiguresToWall({ projectId, counts }: { projectId: string; counts: FigureCounts }) {
  const navigate = useNavigate();
  return <Figures counts={counts} onPick={(key) => navigate(wallHref(projectId, key))} />;
}
