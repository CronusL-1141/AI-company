import { ChevronRight } from 'lucide-react';
import { cn } from '@/lib/utils';

/** The desk's fold: a chevron that turns while open, then its label. What it opens is the caller's. */
export function FoldToggle({ open, onToggle, warn = false, title, children }: {
  open: boolean;
  onToggle: () => void;
  warn?: boolean;
  title?: string;
  children: React.ReactNode;
}) {
  return (
    <button type="button" className={cn('d-fold', warn && 'warn')} aria-expanded={open} onClick={onToggle} title={title}>
      <ChevronRight aria-hidden="true" />{children}
    </button>
  );
}

/** Folded in place: what is inside stays on the page (find-in-page reaches it), only out of sight. */
export function FoldBox({ label, section, className, children }: {
  label: React.ReactNode;
  /** Names the fold for whoever reads the page's markup. */
  section?: string;
  className?: string;
  children: React.ReactNode;
}) {
  return (
    <details className={cn('d-fold-box', className)} data-section={section}>
      <summary className="d-fold"><ChevronRight aria-hidden="true" />{label}</summary>
      {children}
    </details>
  );
}
