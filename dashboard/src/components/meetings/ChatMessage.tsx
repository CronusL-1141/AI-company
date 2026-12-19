import { useState } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { cn } from '@/lib/utils';
import type { MeetingMessage } from '@/types';
import { useT } from '@/i18n';
import { formatTime } from '@/lib/datetime';
import { categoryTag } from '@/lib/seriesColours';

/** A message longer than this many lines or characters opens folded. */
const FOLD_LINES = 12;
const FOLD_CHARS = 900;

function hashName(name: string): number {
  let hash = 0;
  for (let i = 0; i < name.length; i++) {
    hash = (hash << 5) - hash + name.charCodeAt(i);
    hash |= 0;
  }
  return Math.abs(hash);
}

/** One speaker's message: who and when, then what was said (as Markdown); a long one shows its start until opened. */
export function ChatMessage({ message }: { message: MeetingMessage }) {
  const t = useT().meetingDetail;
  // Each speaker keeps one category colour, picked by name.
  const colour = categoryTag(1 + hashName(message.agent_name));
  const long = message.content.length > FOLD_CHARS || message.content.split('\n').length > FOLD_LINES;
  const [open, setOpen] = useState(!long);
  return (
    <article className="d-said" data-message>
      <span className={cn('d-said-ic', colour)} aria-hidden="true">{message.agent_name.charAt(0).toUpperCase()}</span>
      <div>
        <header className="d-meta num">
          <strong>{message.agent_name}</strong>
          <time>{formatTime(message.timestamp)}</time>
        </header>
        <div className={cn('d-said-body md-prose', !open && 'folded')}>
          <ReactMarkdown remarkPlugins={[remarkGfm]}>{message.content}</ReactMarkdown>
        </div>
        {long && (
          <button type="button" className="d-fold" aria-expanded={open} onClick={() => setOpen(!open)}>
            {open ? t.foldMessage : t.wholeMessage}
          </button>
        )}
      </div>
    </article>
  );
}
