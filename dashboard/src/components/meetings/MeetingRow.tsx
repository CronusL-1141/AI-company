import { Link } from 'react-router-dom';
import { LiveIndicator } from '@/components/shared/LiveIndicator';
import type { Meeting } from '@/types';
import { useT } from '@/i18n';
import { formatDateTimeCompact } from '@/lib/datetime';
import { meetingDuration, meetingTitle } from './meetingText';

/** One meeting as a row: its name, who took part and for how long; it opens the meeting. */
export function MeetingRow({ meeting }: { meeting: Meeting }) {
  const t = useT().meetings;
  const active = meeting.status === 'active';
  return (
    <Link to={`/meetings/${meeting.id}`} className="d-row d-meet" data-meeting-row title={meeting.topic}>
      <span className="d-what">
        <strong className="cut">{meetingTitle(meeting.topic)}</strong>
        <small className="d-meta num">
          <span>{t.participantsCount(meeting.participants.length)}</span>
          <span>{meetingDuration(t, meeting.created_at, meeting.concluded_at)}</span>
          <span>{formatDateTimeCompact(meeting.created_at)}</span>
        </small>
      </span>
      {active ? <span className="d-tag ok"><LiveIndicator />{t.statusActive}</span> : <span className="d-tag mute">{t.statusConcluded}</span>}
    </Link>
  );
}
