import { cn } from '@/lib/utils';
import type { MeetingMessage } from '@/types';
import { formatTime } from '@/lib/datetime';
import { categoryTag } from '@/lib/seriesColours';

function hashName(name: string): number {
  let hash = 0;
  for (let i = 0; i < name.length; i++) {
    hash = (hash << 5) - hash + name.charCodeAt(i);
    hash |= 0;
  }
  return Math.abs(hash);
}

export function ChatMessage({ message }: { message: MeetingMessage }) {
  // Each speaker keeps one category colour, picked by name.
  const colorClass = categoryTag(1 + hashName(message.agent_name));

  return (
    <div className="group flex gap-3 py-2">
      {/* Agent avatar */}
      <div
        className={cn(
          'flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-xs font-semibold',
          colorClass,
        )}
      >
        {message.agent_name.charAt(0).toUpperCase()}
      </div>

      {/* Message body */}
      <div className="min-w-0 flex-1">
        <div className="flex items-baseline gap-2">
          <span className={cn('rounded px-1.5 py-0.5 text-xs font-medium', colorClass)}>
            {message.agent_name}
          </span>
          <span className="text-xs text-muted-foreground">
            {formatTime(message.timestamp)}
          </span>
        </div>
        <p className="mt-1 whitespace-pre-wrap text-sm leading-relaxed">
          {message.content}
        </p>
      </div>
    </div>
  );
}
