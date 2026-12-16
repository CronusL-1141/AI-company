import { useId } from 'react';

/** An id usable in `url(#...)`; React's own has characters that are not. */
export function useHatchId(): string {
  return `hatch-${useId().replace(/[^\w-]/g, '')}`;
}

/** Grey stripes: there was activity, and no number for it. */
export function HatchPattern({ id }: { id: string }) {
  return (
    <defs>
      <pattern id={id} width={5} height={5} patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
        <rect width={5} height={5} style={{ fill: 'var(--usage-shade-0)' }} />
        <rect width={2} height={5} style={{ fill: 'var(--usage-hatch)' }} />
      </pattern>
    </defs>
  );
}
