import { useT } from '@/i18n';

/** A list's pages: which rows of how many, which page of how many, and the way to the others. */
export function Pager({ page, size, total, onPage }: {
  /** From 1. */
  page: number;
  size: number;
  total: number;
  onPage: (page: number) => void;
}) {
  const all = useT();
  const t = all.ecosystem;
  const pages = Math.ceil(total / size);
  if (pages <= 1) return null;
  return (
    <nav className="d-bar d-pager" aria-label={t.pageOf(page, pages)}>
      <span className="d-meta num">{t.range((page - 1) * size + 1, Math.min(page * size, total), total)}</span>
      <span className="end d-meta num">{t.pageOf(page, pages)}</span>
      <button type="button" className="d-btn" disabled={page === 1} onClick={() => onPage(page - 1)}>{all.common.previous}</button>
      <button type="button" className="d-btn" disabled={page >= pages} onClick={() => onPage(page + 1)}>{all.common.next}</button>
    </nav>
  );
}
