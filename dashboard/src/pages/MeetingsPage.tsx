import { useState, useMemo } from 'react';
import { Skeleton } from '@/components/ui/skeleton';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Textarea } from '@/components/ui/textarea';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from '@/components/ui/dialog';
import { MeetingCard } from '@/components/meetings/MeetingCard';
import { TeamsNotListed } from '@/components/teams/TeamsNotListed';
import { useToast } from '@/components/shared/useToast';
import { useTeamNames } from '@/api/teams';
import { useProjects } from '@/api/projects';
import { MEETINGS_PER_PAGE, useCreateMeeting, useMeetings } from '@/api/meetings';
import { useT } from '@/i18n';
import { MessageSquare, Plus, Filter, FolderOpen } from 'lucide-react';

type StatusFilter = 'all' | 'active' | 'concluded';

export function MeetingsPage() {
  const t = useT();
  const { data: projectsData, error: projectsError } = useProjects();
  const projects = projectsData?.data ?? [];

  const [projectFilter, setProjectFilter] = useState('__all__');
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('all');
  const [createOpen, setCreateOpen] = useState(false);
  const [newTopic, setNewTopic] = useState('');
  const [newAgenda, setNewAgenda] = useState('');
  const [newTeamId, setNewTeamId] = useState('');

  const [page, setPage] = useState(0);

  const projectId = projectFilter === '__all__' ? '' : projectFilter;
  const { data: teamsData, error: teamsError } = useTeamNames(projectId);
  const teams = teamsData?.data ?? [];

  const createMeeting = useCreateMeeting();
  const { showToast, toastNode } = useToast();

  const { data: meetingPage, isLoading, error: meetingsError } = useMeetings({
    projectId, status: statusFilter === 'all' ? undefined : statusFilter, page,
  });
  const error = meetingsError ?? teamsError ?? projectsError;
  const meetings = useMemo(() => meetingPage?.data ?? [], [meetingPage]);
  const total = meetingPage?.total ?? 0;
  // Counts of a page not loaded are unknown, not zero.
  const activeCount = meetingPage ? meetingPage.by_status.active ?? 0 : '--';
  const concludedCount = meetingPage ? meetingPage.by_status.concluded ?? 0 : '--';
  const everyCount = meetingPage ? Object.values(meetingPage.by_status).reduce((sum, count) => sum + count, 0) : '--';
  const activeMeetings = useMemo(() => meetings.filter((m) => m.status === 'active'), [meetings]);
  const concludedMeetings = useMemo(() => meetings.filter((m) => m.status === 'concluded'), [meetings]);

  function showStatus(status: StatusFilter) {
    setStatusFilter(status);
    setPage(0);
  }

  function handleCreate() {
    if (!newTopic.trim() || !newTeamId) return;
    const topic = newAgenda.trim()
      ? `${newTopic.trim()}\n\n${t.meetings.agendaPrefix}: ${newAgenda.trim()}`
      : newTopic.trim();
    createMeeting.mutate(
      { team_id: newTeamId, topic },
      {
        onSuccess: () => {
          setCreateOpen(false);
          setNewTopic('');
          setNewAgenda('');
          setNewTeamId('');
          showToast(t.meetings.createHint);
        },
      },
    );
  }

  return (
    <div className="space-y-6">
      {toastNode}

      {/* Header */}
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-2">
          <MessageSquare className="h-5 w-5 text-muted-foreground" />
          <h1 className="text-lg font-semibold">{t.meetings.title}</h1>
        </div>

        <div className="flex items-center gap-3">
          {/* Project filter */}
          <Select value={projectFilter} onValueChange={(v) => { setProjectFilter(v ?? '__all__'); setPage(0); }}>
            <SelectTrigger className="h-8 w-[180px] text-sm">
              <FolderOpen className="mr-1.5 h-3.5 w-3.5" />
              <SelectValue placeholder={t.common.allProjects} />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="__all__">{t.common.allProjects}</SelectItem>
              {projects.map((p) => (
                <SelectItem key={p.id} value={p.id}>
                  {p.name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>

          {/* Status filter */}
          <div className="flex items-center gap-1.5">
            <Filter className="h-3.5 w-3.5 text-muted-foreground" />
            <div className="flex rounded-lg border border-input bg-muted/30 p-0.5">
              <button
                onClick={() => showStatus('all')}
                className={`rounded-md px-2.5 py-1 text-xs font-medium transition-colors ${
                  statusFilter === 'all'
                    ? 'bg-background text-foreground shadow-sm'
                    : 'text-muted-foreground hover:text-foreground'
                }`}
              >
                {t.meetings.all(everyCount)}
              </button>
              <button
                onClick={() => showStatus('active')}
                className={`rounded-md px-2.5 py-1 text-xs font-medium transition-colors ${
                  statusFilter === 'active'
                    ? 'bg-background text-foreground shadow-sm'
                    : 'text-muted-foreground hover:text-foreground'
                }`}
              >
                {t.meetings.active(activeCount)}
              </button>
              <button
                onClick={() => showStatus('concluded')}
                className={`rounded-md px-2.5 py-1 text-xs font-medium transition-colors ${
                  statusFilter === 'concluded'
                    ? 'bg-background text-foreground shadow-sm'
                    : 'text-muted-foreground hover:text-foreground'
                }`}
              >
                {t.meetings.concluded(concludedCount)}
              </button>
            </div>
          </div>

          {/* Create meeting */}
          {teams.length > 0 && (
            <Dialog open={createOpen} onOpenChange={setCreateOpen}>
              <DialogTrigger
                render={
                  <Button size="sm">
                    <Plus className="h-4 w-4" />
                    {t.meetings.createMeeting}
                  </Button>
                }
              />
              <DialogContent className="sm:max-w-md">
                <DialogHeader>
                  <DialogTitle>{t.meetings.createTitle}</DialogTitle>
                  <DialogDescription>
                    {t.meetings.createDesc}
                  </DialogDescription>
                  <p className="text-xs text-muted-foreground">{t.meetings.createHint}</p>
                </DialogHeader>
                <div className="space-y-4">
                  <div className="space-y-2">
                    <Label htmlFor="meeting-team">{t.meetings.selectTeam}</Label>
                    <Select
                      value={newTeamId}
                      onValueChange={(v) => setNewTeamId(v ?? '')}
                    >
                      <SelectTrigger className="w-full" id="meeting-team">
                        <SelectValue placeholder={t.meetings.selectTeamPlaceholder} />
                      </SelectTrigger>
                      <SelectContent>
                        {teams.map((tm) => (
                          <SelectItem key={tm.id} value={tm.id}>
                            {tm.name}
                          </SelectItem>
                        ))}
                        <TeamsNotListed count={(teamsData?.total ?? 0) - teams.length} />
                      </SelectContent>
                    </Select>
                  </div>
                  <div className="space-y-2">
                    <Label htmlFor="meeting-topic">{t.meetings.topicLabel}</Label>
                    <Input
                      id="meeting-topic"
                      placeholder={t.meetings.topicPlaceholder}
                      value={newTopic}
                      onChange={(e) => setNewTopic(e.target.value)}
                    />
                  </div>
                  <div className="space-y-2">
                    <Label htmlFor="meeting-agenda">
                      {t.meetings.agendaLabel}{' '}
                      <span className="text-muted-foreground font-normal">
                        {t.meetings.agendaOptional}
                      </span>
                    </Label>
                    <Textarea
                      id="meeting-agenda"
                      placeholder={t.meetings.agendaPlaceholder}
                      value={newAgenda}
                      onChange={(e) => setNewAgenda(e.target.value)}
                      rows={3}
                    />
                  </div>
                </div>
                <DialogFooter>
                  <Button
                    onClick={handleCreate}
                    disabled={
                      !newTopic.trim() ||
                      !newTeamId ||
                      createMeeting.isPending
                    }
                  >
                    {createMeeting.isPending ? t.common.creating : t.meetings.createMeeting}
                  </Button>
                </DialogFooter>
              </DialogContent>
            </Dialog>
          )}
        </div>
      </div>

      {isLoading ? (
        <div className="space-y-4">
          <Skeleton className="h-6 w-32" />
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
            {Array.from({ length: 3 }).map((_, i) => (
              <Skeleton key={i} className="h-24" />
            ))}
          </div>
        </div>
      ) : error ? (
        <p role="alert" className="text-sm text-destructive-ink">{t.common.loadFailed(error.message)}</p>
      ) : meetings.length === 0 ? (
        <div className="rounded-lg border bg-muted/30 p-12 text-center">
          <MessageSquare className="mx-auto h-10 w-10 text-muted-foreground" />
          <p className="mt-3 text-sm text-muted-foreground">
            {statusFilter === 'all'
              ? t.meetings.noMeetings
              : statusFilter === 'active'
                ? t.meetings.noActiveMeetings
                : t.meetings.noConcludedMeetings}
          </p>
        </div>
      ) : (
        <>
          {/* Active meetings */}
          {activeMeetings.length > 0 && (
            <section className="space-y-3">
              <h2 className="text-sm font-medium text-muted-foreground">
                {t.meetings.activeSection(activeCount)}
              </h2>
              <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
                {activeMeetings.map((meeting) => (
                  <MeetingCard key={meeting.id} meeting={meeting} />
                ))}
              </div>
            </section>
          )}

          {/* Concluded meetings */}
          {concludedMeetings.length > 0 && (
            <section className="space-y-3">
              <h2 className="text-sm font-medium text-muted-foreground">
                {t.meetings.concludedSection(concludedCount)}
              </h2>
              <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
                {concludedMeetings.map((meeting) => (
                  <MeetingCard key={meeting.id} meeting={meeting} />
                ))}
              </div>
            </section>
          )}

          {total > MEETINGS_PER_PAGE && (
            <div className="flex items-center justify-end gap-2">
              <Button size="sm" variant="outline" disabled={page === 0} onClick={() => setPage(page - 1)}>
                {t.common.previous}
              </Button>
              <span className="text-xs tabular-nums text-muted-foreground">{page + 1}</span>
              <Button size="sm" variant="outline" disabled={(page + 1) * MEETINGS_PER_PAGE >= total}
                onClick={() => setPage(page + 1)}>
                {t.common.next}
              </Button>
            </div>
          )}
        </>
      )}
    </div>
  );
}
