import { useEffect, useMemo, useRef } from 'react';
import { Link, useParams } from 'react-router-dom';
import { ChevronLeft } from 'lucide-react';
import { Skeleton } from '@/components/ui/skeleton';
import { LoadingRows } from '@/components/desk/LoadingRows';
import { FoldBox } from '@/components/desk/Fold';
import { LiveIndicator } from '@/components/shared/LiveIndicator';
import { ChatMessage } from '@/components/meetings/ChatMessage';
import { meetingAgenda, meetingDuration, meetingTitle } from '@/components/meetings/meetingText';
import { useMeeting, useMeetingMessages } from '@/api/meetings';
import { useT } from '@/i18n';
import type { MeetingMessage } from '@/types';
import { formatDateTimeCompact, serverTimeMs } from '@/lib/datetime';

/** An agenda longer than this opens folded. */
const AGENDA_FOLD = 280;

/** The messages by round, each round in the order spoken. */
function byRound(messages: MeetingMessage[]): [number, MeetingMessage[]][] {
  const rounds = new Map<number, MeetingMessage[]>();
  for (const message of messages) rounds.set(message.round_number, [...(rounds.get(message.round_number) ?? []), message]);
  return [...rounds.entries()].sort(([a], [b]) => a - b)
    .map(([round, said]) => [round, [...said].sort((a, b) => serverTimeMs(a.timestamp) - serverTimeMs(b.timestamp))]);
}

/**
 * /meetings/:id: what a meeting is about and what was said, round by round. A meeting going on
 * brings its latest message into view as it comes.
 */
export function MeetingDetailPage() {
  const t = useT();
  const d = t.meetingDetail;
  const { meetingId = '' } = useParams<{ meetingId: string }>();
  const { data: meetingData, isLoading, error } = useMeeting(meetingId);
  const { data: messagesData, isLoading: messagesLoading, error: messagesError } = useMeetingMessages(meetingId);
  const meeting = meetingData?.data;
  const messages = useMemo(() => messagesData?.data ?? [], [messagesData?.data]);
  const rounds = useMemo(() => byRound(messages), [messages]);
  const active = meeting?.status === 'active';

  const latest = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (active) latest.current?.scrollIntoView({ block: 'end' });
  }, [active, messages]);

  const back = <Link to="/meetings" className="d-crumb"><ChevronLeft aria-hidden="true" />{d.backToList}</Link>;
  if (isLoading) {
    return <div className="d-page">{back}<Skeleton className="h-8 w-1/2" /><Skeleton className="h-40 w-full" /></div>;
  }
  if (error || !meeting) {
    return <div className="d-page">{back}<p role="alert" className="d-trouble inline">{error ? d.loadFailed(error.message) : d.notFound}</p></div>;
  }

  const agenda = meetingAgenda(meeting.topic);
  return (
    <div className="d-page d-meeting">
      {back}
      <header className="d-phead">
        <div className="d-ttl">
          <h2>{meetingTitle(meeting.topic)}</h2>
          <p className="d-meta num">
            {active ? <span className="d-tag ok"><LiveIndicator />{d.statusActive}</span> : <span className="d-tag mute">{d.statusEnded}</span>}
            <span title={meeting.participants.join('\n')}>{d.participants(meeting.participants.length)}</span>
            <span>{meetingDuration(t.meetings, meeting.created_at, meeting.concluded_at)}</span>
            <span>{formatDateTimeCompact(meeting.created_at)}</span>
            {rounds.length > 0 && <span>{d.rounds(rounds.length)}</span>}
          </p>
        </div>
      </header>
      {agenda && (agenda.length > AGENDA_FOLD
        ? <FoldBox label={d.agenda} section="agenda"><p className="d-agenda">{agenda}</p></FoldBox>
        : <p className="d-agenda">{agenda}</p>)}

      <section className="d-panel d-talk" aria-label={d.discussion}>
        {messagesLoading && <LoadingRows />}
        {messagesError && <p role="alert" className="d-trouble inline">{d.loadFailed(messagesError.message)}</p>}
        {!messagesLoading && !messagesError && messages.length === 0 && <p className="d-none">{d.noMessages}</p>}
        {rounds.map(([round, said]) => (
          <section key={round} className="d-block" aria-label={d.round(round)}>
            <h3 className="d-round">{d.round(round)}</h3>
            {said.map((message) => <ChatMessage key={message.id} message={message} />)}
          </section>
        ))}
        <div ref={latest} />
      </section>
    </div>
  );
}
