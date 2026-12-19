import { useState } from 'react';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Textarea } from '@/components/ui/textarea';
import { NeedsCurrentService } from '@/components/shared/NeedsCurrentService';
import { TeamsNotListed } from '@/components/teams/TeamsNotListed';
import { useServiceIsOld } from '@/api/health';
import { useCreateTask, type TaskWriteResponse } from '@/api/tasks';
import { useTeamNames } from '@/api/teams';
import { useT } from '@/i18n';
import type { Task } from '@/types';
import { TaskManagementFields, managementDraft, managementPayload, managementValid } from './TaskManagementFields';

/**
 * A new task on the project's wall. Closes on success (the page shows what the service said);
 * a refused write stays open with the reason.
 */
export function NewTaskDialog({ projectId, open, onOpenChange, options, onCreated }: {
  projectId: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Tasks already on the wall, for the parent and dependency pickers. */
  options: Task[];
  onCreated: (response: TaskWriteResponse) => void;
}) {
  const t = useT();
  const [title, setTitle] = useState('');
  const [description, setDescription] = useState('');
  const [teamId, setTeamId] = useState('');
  const [management, setManagement] = useState(managementDraft);
  const [autoStart, setAutoStart] = useState(false);
  const create = useCreateTask();
  // The project's teams: only this dialog needs them; an older service has no such route.
  const serviceIsOld = useServiceIsOld();
  const { data: teamsData } = useTeamNames(projectId, open && !!projectId && serviceIsOld === false);
  const teams = teamsData?.data ?? [];
  const ready = !!title.trim() && managementValid(management) && (!teamId || teams.some((team) => team.id === teamId));

  // A closed dialog forgets the last refusal: the next opening starts clean.
  const change = (next: boolean) => {
    if (!next) create.reset();
    onOpenChange(next);
  };

  function submit() {
    if (!projectId || !ready) return;
    create.mutate(
      { project_id: projectId, team_id: teamId || undefined, title: title.trim(), description, ...managementPayload(management), auto_start: autoStart },
      {
        onSuccess: (response) => {
          onCreated(response);
          change(false);
          setTitle('');
          setDescription('');
          setTeamId('');
          setManagement(managementDraft());
          setAutoStart(false);
        },
      },
    );
  }

  return (
    <Dialog open={open} onOpenChange={change}>
      <DialogContent className="sm:max-w-lg max-h-[85vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{t.tasks.createTask}</DialogTitle>
        </DialogHeader>
        <div className="space-y-4">
          <div className="space-y-2">
            <Label htmlFor="task-title">{t.tasks.taskTitle}</Label>
            <Input id="task-title" placeholder={t.tasks.taskTitlePlaceholder} value={title} onChange={(e) => setTitle(e.target.value)} />
          </div>
          <div className="space-y-2">
            <Label htmlFor="task-desc">{t.tasks.taskDesc}</Label>
            <Textarea id="task-desc" placeholder={t.tasks.taskDescPlaceholder} value={description} onChange={(e) => setDescription(e.target.value)} rows={4} />
          </div>
          <div className="space-y-2">
            <Label htmlFor="task-team">{t.tasks.targetTeam}</Label>
            <NeedsCurrentService>
              <select id="task-team" className="h-9 w-full rounded-md border bg-background px-3 text-sm focus-visible:ring-2 focus-visible:ring-ring" value={teamId} onChange={(e) => setTeamId(e.target.value)}>
                <option value="">{t.taskManage.projectOnly}</option>
                {teams.map((team) => <option key={team.id} value={team.id}>{team.name}</option>)}
              </select>
            </NeedsCurrentService>
            <TeamsNotListed count={(teamsData?.total ?? 0) - teams.length} />
          </div>
          <TaskManagementFields draft={management} onChange={setManagement} prefix="new-task" options={options} />
          <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" className="focus-visible:ring-2 focus-visible:ring-ring" checked={autoStart} onChange={(e) => setAutoStart(e.target.checked)} />
            {t.taskManage.autoStart}
          </label>
          {create.isError && <p role="alert" className="text-sm text-destructive-ink">{t.common.submitFailed(create.error.message)}</p>}
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={() => change(false)}>{t.common.cancel}</Button>
          <Button onClick={submit} disabled={!ready || create.isPending}>
            {create.isPending ? t.common.submitting : t.tasks.submit}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
