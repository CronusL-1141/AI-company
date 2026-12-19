import { useState } from 'react';
import { Link } from 'react-router-dom';
import { Plus, Trash2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Skeleton } from '@/components/ui/skeleton';
import { Textarea } from '@/components/ui/textarea';
import { Bot } from '@/components/desk/Bot';
import { figures } from '@/components/desk/deskModel';
import { Figures } from '@/components/desk/Figures';
import { useDeskOverview } from '@/components/desk/useDeskOverview';
import { ConfirmDialog } from '@/components/shared/ConfirmDialog';
import { RelativeTime } from '@/components/shared/RelativeTime';
import { useToast } from '@/components/shared/useToast';
import { priorityConfig } from '@/components/tasks/TaskCard';
import { useCreateProject, useDeleteProject, useProjectBriefs, useProjects, type ProjectBrief } from '@/api/projects';
import type { Overview } from '@/api/overview';
import { useT } from '@/i18n';
import { formatDate, formatDateTime, serverTimeMs } from '@/lib/datetime';
import { cn } from '@/lib/utils';
import type { Project } from '@/types';
import { FoldToggle } from '@/components/desk/Fold';

const RUNNING_SHOWN = 4;

/** One project: how it stands (the overview's figures), who is at work in it, and what comes next. */
function ProjectCard({ project, brief, briefLoading, overview, onDelete }: {
  project: Project;
  brief: ProjectBrief | undefined;
  briefLoading: boolean;
  overview: Overview | undefined;
  onDelete: () => void;
}) {
  const t = useT();
  const [open, setOpen] = useState(false);
  const counts = overview ? figures(overview, project.id) : { done: null, doing: null, stuck: null, todo: null };
  const running = overview?.sessions?.filter((session) => session.project_id === project.id) ?? [];
  const active = brief?.status === 'active';
  return (
    <article className="d-proj" aria-label={project.name}>
      <header>
        <Link className="name cut" to={`/projects/${project.id}`} title={project.name}>{project.name}</Link>
        {briefLoading ? <Skeleton className="h-5 w-12" />
          : brief ? <span className={cn('d-tag', active ? 'ok' : 'mute')}>{active ? t.projects.statusActive : t.projects.statusInactive}</span>
            : <span className="d-tag mute" title={t.common.notLoaded}>—</span>}
        <button type="button" className="d-icon end" aria-label={t.projects.deleteNamed(project.name)} onClick={onDelete}>
          <Trash2 aria-hidden="true" />
        </button>
      </header>
      <p className="desc" title={project.description || undefined}>{project.description || '—'}</p>
      <Figures counts={counts} compact />
      {running.length > 0 && (
        <p className="d-proj-run">
          <span className="bots">{running.slice(0, RUNNING_SHOWN).map((session) => <Bot key={session.session_id} harness={session.harness} />)}</span>
          {t.projects.sessionsRunning(running.length)}
        </p>
      )}
      <p className="d-meta num">
        {brief && <span>{t.projects.lastActive} <RelativeTime date={brief.last_activity_at ?? project.updated_at} /></span>}
        <span title={formatDateTime(project.created_at)}>{t.projects.createdOn(formatDate(project.created_at))}</span>
      </p>
      {brief && (
        <div className="d-proj-more">
          <FoldToggle open={open} onToggle={() => setOpen(!open)}>{t.projects.more(brief.top_tasks.length)}</FoldToggle>
          {open && (
            <div className="d-block">
              <p className="d-meta num">
                <span>{t.projects.expandActiveTeams(brief.active_teams)}</span>
                <span>{t.projects.expandPendingTasks(brief.pending_tasks)}</span>
              </p>
              <div className="d-rows">
                {brief.top_tasks.map((task, index) => {
                  const priority = priorityConfig(task.priority, t);
                  const row = (
                    <>
                      <span className={cn('d-tag', priority.className)}>{priority.label}</span>
                      <span className="d-what"><strong className="cut">{task.title}</strong></span>
                    </>
                  );
                  return task.id
                    ? <Link key={task.id} className="d-row" to={`/tasks?project=${project.id}&task=${task.id}`}>{row}</Link>
                    : <div key={index} className="d-row">{row}</div>;
                })}
              </div>
            </div>
          )}
        </div>
      )}
    </article>
  );
}

/** Every project, the ones at work first: open one, start a new one, or delete one. */
export function ProjectsPage() {
  const t = useT();
  const { data, isLoading, error } = useProjects();
  const { data: briefs, isLoading: briefsLoading } = useProjectBriefs();
  const { data: overview } = useDeskOverview();
  const createProject = useCreateProject();
  const deleteProject = useDeleteProject();
  const { showToast, toastNode } = useToast();

  const [createOpen, setCreateOpen] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<Project | null>(null);
  const [newName, setNewName] = useState('');
  const [newDesc, setNewDesc] = useState('');
  const [newRootPath, setNewRootPath] = useState('');

  // At work first, then the latest changed.
  const projects = [...(data?.data ?? [])].sort((a, b) => {
    const aActive = briefs?.get(a.id)?.status === 'active' ? 0 : 1;
    const bActive = briefs?.get(b.id)?.status === 'active' ? 0 : 1;
    if (aActive !== bActive) return aActive - bActive;
    return serverTimeMs(b.updated_at ?? b.created_at) - serverTimeMs(a.updated_at ?? a.created_at);
  });

  function handleCreate(e: React.FormEvent) {
    e.preventDefault();
    const name = newName.trim();
    if (!name) return;
    createProject.mutate(
      { name, description: newDesc.trim() || undefined, root_path: newRootPath.trim() || undefined },
      {
        onSuccess: () => {
          setCreateOpen(false);
          setNewName('');
          setNewDesc('');
          setNewRootPath('');
          showToast(t.projects.created(name));
        },
      },
    );
  }

  function confirmDelete() {
    if (!deleteTarget) return;
    const name = deleteTarget.name;
    deleteProject.mutate(deleteTarget.id, {
      onSuccess: () => { setDeleteTarget(null); showToast(t.projects.deleted(name)); },
    });
  }

  return (
    <div className="d-page">
      {toastNode}
      <div className="d-bar">
        {data && <span className="d-none num">{t.projects.count(projects.length)}</span>}
        <button type="button" className="d-btn solid end" onClick={() => { createProject.reset(); setCreateOpen(true); }}>
          <Plus className="d-ic" aria-hidden="true" />{t.projects.createProject}
        </button>
      </div>

      {isLoading ? (
        <div className="d-projects">{[0, 1, 2].map((i) => <Skeleton key={i} className="h-48" />)}</div>
      ) : error ? (
        <p role="alert" className="d-trouble inline">{t.projects.loadFailed(error.message)}</p>
      ) : projects.length === 0 ? (
        <p className="d-none">{t.projects.noProjects}</p>
      ) : (
        <div className="d-projects">
          {projects.map((project) => (
            <ProjectCard key={project.id} project={project} brief={briefs?.get(project.id)} briefLoading={briefsLoading}
              overview={overview} onDelete={() => { deleteProject.reset(); setDeleteTarget(project); }} />
          ))}
        </div>
      )}

      <ConfirmDialog
        open={!!deleteTarget}
        title={t.projects.confirmDeleteTitle(deleteTarget?.name ?? '')}
        lost={t.projects.deleteLoses}
        scope={t.projects.deleteScope}
        confirmLabel={t.projects.confirmDelete}
        busyLabel={t.common.deleting}
        busy={deleteProject.isPending}
        error={deleteProject.isError ? t.common.submitFailed(deleteProject.error.message) : null}
        onConfirm={confirmDelete}
        onCancel={() => setDeleteTarget(null)}
      />

      <Dialog open={createOpen} onOpenChange={setCreateOpen}>
        <DialogContent className="sm:max-w-md">
          <form onSubmit={handleCreate}>
            <DialogHeader>
              <DialogTitle>{t.projects.createTitle}</DialogTitle>
            </DialogHeader>
            <div className="grid gap-4 py-4">
              <div className="grid gap-2">
                <Label htmlFor="project-name">{t.projects.projectName}</Label>
                <Input id="project-name" placeholder={t.projects.projectNamePlaceholder} value={newName} onChange={(e) => setNewName(e.target.value)} required />
              </div>
              <div className="grid gap-2">
                <Label htmlFor="project-desc">{t.projects.projectDesc}</Label>
                <Textarea id="project-desc" placeholder={t.projects.projectDescPlaceholder} value={newDesc} onChange={(e) => setNewDesc(e.target.value)} />
              </div>
              <div className="grid gap-2">
                <Label htmlFor="project-root">{t.projects.rootPath}</Label>
                <Input id="project-root" placeholder={t.projects.rootPathPlaceholder} value={newRootPath} onChange={(e) => setNewRootPath(e.target.value)} />
              </div>
              {createProject.isError && (
                <p role="alert" className="text-sm text-destructive-ink">{t.common.submitFailed(createProject.error.message)}</p>
              )}
            </div>
            <DialogFooter>
              <Button type="submit" disabled={createProject.isPending || !newName.trim()}>
                {createProject.isPending ? t.common.creating : t.common.create}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
    </div>
  );
}
