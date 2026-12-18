import { cn } from '@/lib/utils';

/** The product icon's robot in a host's colour: coral for Claude Code, ink for Codex. */
const EYES = {
  open: 'M9 13v2M15 13v2',
  shut: 'M8.2 14.4h1.6M14.2 14.4h1.6',
};

export function hostClass(harness: string | null | undefined): 'claude-code' | 'codex' | 'unknown' {
  return harness === 'codex' ? 'codex' : harness === 'claude-code' ? 'claude-code' : 'unknown';
}

export function Bot({ harness, mood = 'open', className }: {
  harness: string | null | undefined; mood?: keyof typeof EYES; className?: string;
}) {
  const host = hostClass(harness);
  const eye = host === 'codex' ? 'var(--d-eye-codex)' : 'var(--d-eye-claude)';
  return (
    <span className={cn('d-bot', host !== 'claude-code' && host, mood === 'shut' && 'shut', className)} aria-hidden="true">
      <svg viewBox="1 3 22 18" fill="none" strokeLinecap="round" strokeLinejoin="round" strokeWidth="1.8">
        <g stroke="currentColor">
          <path d="M12 8V4.4H8.6M2 14h2M20 14h2" />
          <rect x="4" y="8" width="16" height="12" rx="3" fill="currentColor" />
        </g>
        <g className="eyes" stroke={eye}><path d={EYES[mood]} /></g>
      </svg>
    </span>
  );
}

/** The product mark beside its name. */
export function Mark() {
  return (
    <span className="d-mark" aria-hidden="true">
      <svg viewBox="0 0 30 30" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
        <g transform="translate(4.2 4.2) scale(.9)">
          <path d="M12 8V4H8M2 14h2m16 0h2m-7-1v2m-6-2v2" />
          <rect width="16" height="12" x="4" y="8" rx="2" />
        </g>
      </svg>
    </span>
  );
}
