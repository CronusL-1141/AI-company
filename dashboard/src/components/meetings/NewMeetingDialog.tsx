import { useState } from 'react';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { Textarea } from '@/components/ui/textarea';
import { TeamsNotListed } from '@/components/teams/TeamsNotListed';
import { useCreateMeeting } from '@/api/meetings';
import { useTeamNames } from '@/api/teams';
import { useT } from '@/i18n';

/**
 * A new meeting of a team. Its teams are read once the dialog opens; it closes on success (the page
 * says so), a refused write stays open with the reason.
 */
export function NewMeetingDialog({ projectId, open, onOpenChange, onCreated }: {
  projectId: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onCreated: (topic: string) => void;
}) {
  const t = useT();
  const m = t.meetings;
  const [teamId, setTeamId] = useState('');
  const [topic, setTopic] = useState('');
  const [agenda, setAgenda] = useState('');
  const create = useCreateMeeting();
  const teams = useTeamNames(projectId, open);
  const listed = teams.data?.data ?? [];
  const ready = !!topic.trim() && listed.some((team) => team.id === teamId);

  // A closed dialog forgets the last refusal: the next opening starts clean.
  const change = (next: boolean) => {
    if (!next) create.reset();
    onOpenChange(next);
  };

  function submit() {
    if (!ready) return;
    const name = topic.trim();
    create.mutate(
      { team_id: teamId, topic: agenda.trim() ? `${name}\n\n${m.agendaPrefix}: ${agenda.trim()}` : name },
      {
        onSuccess: () => {
          onCreated(name);
          change(false);
          setTopic('');
          setAgenda('');
          setTeamId('');
        },
      },
    );
  }

  return (
    <Dialog open={open} onOpenChange={change}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>{m.createTitle}</DialogTitle>
        </DialogHeader>
        <div className="space-y-4">
          <div className="space-y-2">
            <Label htmlFor="meeting-team">{m.selectTeam}</Label>
            <Select value={teamId} onValueChange={(value) => setTeamId(value ?? '')}>
              <SelectTrigger className="w-full" id="meeting-team">
                <SelectValue placeholder={m.selectTeamPlaceholder}>
                  {(value: string) => listed.find((team) => team.id === value)?.name ?? m.selectTeamPlaceholder}
                </SelectValue>
              </SelectTrigger>
              <SelectContent>
                {listed.map((team) => <SelectItem key={team.id} value={team.id}>{team.name}</SelectItem>)}
                <TeamsNotListed count={(teams.data?.total ?? 0) - listed.length} />
              </SelectContent>
            </Select>
            {teams.error && <p role="alert" className="text-sm text-destructive-ink">{t.common.loadFailed(teams.error.message)}</p>}
            {teams.data && listed.length === 0 && <p className="text-sm text-muted-foreground">{m.noTeams}</p>}
          </div>
          <div className="space-y-2">
            <Label htmlFor="meeting-topic">{m.topicLabel}</Label>
            <Input id="meeting-topic" placeholder={m.topicPlaceholder} value={topic} onChange={(e) => setTopic(e.target.value)} />
          </div>
          <div className="space-y-2">
            <Label htmlFor="meeting-agenda">
              {m.agendaLabel} <span className="font-normal text-muted-foreground">{m.agendaOptional}</span>
            </Label>
            <Textarea id="meeting-agenda" placeholder={m.agendaPlaceholder} value={agenda} onChange={(e) => setAgenda(e.target.value)} rows={3} />
          </div>
          {create.isError && <p role="alert" className="text-sm text-destructive-ink">{t.common.submitFailed(create.error.message)}</p>}
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={() => change(false)}>{t.common.cancel}</Button>
          <Button onClick={submit} disabled={!ready || create.isPending}>
            {create.isPending ? t.common.creating : m.createMeeting}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
