import type { ReactNode } from 'react';

/** A chart as one of the desk's panels: its title and, at the right, what it shows or the control that changes it. */
export function ChartCard({ title, aside, children }: { title: string; aside?: ReactNode; children: ReactNode }) {
  return (
    <section className="d-panel d-chart" aria-label={title}>
      <header>
        <h2>{title}</h2>
        <div className="aside">{aside}</div>
      </header>
      {children}
    </section>
  );
}
