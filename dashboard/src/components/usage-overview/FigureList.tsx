export interface Figure {
  label: string;
  value: string;
  color?: string;
}

/** Names on the left, their numbers on the right. */
export function FigureList({ figures }: { figures: Figure[] }) {
  return (
    <dl className="grid grid-cols-[auto_auto] justify-between gap-x-4">
      {figures.map((figure, index) => (
        <div key={index} className="col-span-2 grid grid-cols-subgrid">
          <dt className="flex items-center gap-1.5">
            {figure.color && <i className="inline-block size-2 shrink-0 rounded-[2px]" style={{ background: figure.color }} />}
            {figure.label}
          </dt>
          <dd className="text-right tabular-nums">{figure.value}</dd>
        </div>
      ))}
    </dl>
  );
}
