import { useState } from 'react';
import { Plus } from 'lucide-react';
import { LoadingRows } from '@/components/desk/LoadingRows';
import { ProjectFilter } from '@/components/desk/ProjectFilter';
import { useAddressParam } from '@/hooks/useAddressParam';
import { MeetingRow } from '@/components/meetings/MeetingRow';
import { NewMeetingDialog } from '@/components/meetings/NewMeetingDialog';
import { useToast } from '@/components/shared/useToast';
import { MEETINGS_PER_PAGE, useMeetings } from '@/api/meetings';
import { useT } from '@/i18n';
import type { Meeting } from '@/types';
import { cn } from '@/lib/utils';

type StatusFilter = 'all' | Meeting['status'];
const STATUSES: StatusFilter[] = ['all', 'active', 'concluded'];

/**
 * /meetings: the meetings going on, then the ended ones, newest first; a row opens one. The project
 * and the status are in the address. A new meeting is started from the bar.
 */
export function MeetingsPage() {
  const t = useT();
  const m = t.meetings;
  const [project, setProject] = useAddressParam('project');
  const [statusParam, setStatusParam] = useAddressParam('status');
  const status: StatusFilter = STATUSES.includes(statusParam as StatusFilter) ? statusParam as StatusFilter : 'all';
  const [page, setPage] = useState(0);
  const [createOpen, setCreateOpen] = useState(false);
  const { showToast, toastNode } = useToast();

  const { data, isLoading, error } = useMeetings({ projectId: project, status: status === 'all' ? undefined : status, page });
  const meetings = data?.data ?? [];
  const total = data?.total ?? 0;
  // Counts of a page not loaded are unknown, not zero.
  const counts: Record<StatusFilter, number | string> = data
    ? { all: Object.values(data.by_status).reduce((sum, n) => sum + n, 0), active: data.by_status.active ?? 0, concluded: data.by_status.concluded ?? 0 }
    : { all: '--', active: '--', concluded: '--' };
  const going = meetings.filter((meeting) => meeting.status === 'active');
  const ended = meetings.filter((meeting) => meeting.status === 'concluded');
  const label: Record<StatusFilter, (n: number | string) => string> = { all: m.all, active: m.active, concluded: m.concluded };
  const empty = { all: m.noMeetings, active: m.noActiveMeetings, concluded: m.noConcludedMeetings }[status];

  const narrow = (apply: () => void) => { apply(); setPage(0); };

  return (
    <div className="d-page d-meetings">
      {toastNode}
      <div className="d-bar">
        <ProjectFilter value={project} onChange={(id) => narrow(() => setProject(id))} />
        <div className="d-faces" role="group" aria-label={m.statusLabel}>
          {STATUSES.map((key) => (
            <button key={key} type="button" className={cn('d-face num', status === key && 'on')} aria-pressed={status === key}
              onClick={() => narrow(() => setStatusParam(key === 'all' ? '' : key))}>
              {label[key](counts[key])}
            </button>
          ))}
        </div>
        <button type="button" className="d-btn solid end" onClick={() => setCreateOpen(true)}>
          <Plus aria-hidden="true" />{m.createMeeting}
        </button>
      </div>

      {isLoading && <div className="d-panel"><LoadingRows /></div>}
      {error && <p role="alert" className="d-trouble inline">{t.common.loadFailed(error.message)}</p>}
      {!isLoading && !error && meetings.length === 0 && <p className="d-none">{empty}</p>}
      {going.length > 0 && (
        <section className="d-panel d-block" aria-label={m.activeSection(counts.active)}>
          <h3>{m.activeSection(counts.active)}</h3>
          <div className="d-rows">{going.map((meeting) => <MeetingRow key={meeting.id} meeting={meeting} />)}</div>
        </section>
      )}
      {ended.length > 0 && (
        <section className="d-panel d-block" aria-label={m.concludedSection(counts.concluded)}>
          <h3>{m.concludedSection(counts.concluded)}</h3>
          <div className="d-rows grid">{ended.map((meeting) => <MeetingRow key={meeting.id} meeting={meeting} />)}</div>
        </section>
      )}
      {total > MEETINGS_PER_PAGE && (
        <div className="d-bar">
          <button type="button" className="d-btn end" disabled={page === 0} onClick={() => setPage(page - 1)}>{t.common.previous}</button>
          <span className="d-meta num">{page + 1}</span>
          <button type="button" className="d-btn" disabled={(page + 1) * MEETINGS_PER_PAGE >= total} onClick={() => setPage(page + 1)}>{t.common.next}</button>
        </div>
      )}

      <NewMeetingDialog projectId={project} open={createOpen} onOpenChange={setCreateOpen}
        onCreated={(topic) => showToast(m.created(topic))} />
    </div>
  );
}
