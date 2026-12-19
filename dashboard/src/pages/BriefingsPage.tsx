import { useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { Button } from '@/components/ui/button';
import { Skeleton } from '@/components/ui/skeleton';
import { Textarea } from '@/components/ui/textarea';
import { Label } from '@/components/ui/label';
import { Switch } from '@/components/ui/switch';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { FoldBox } from '@/components/desk/Fold';
import { LevelTag, type Level } from '@/components/shared/LevelTag';
import { Tally } from '@/components/desk/Tally';
import { useToast } from '@/components/shared/useToast';
import { WaitingUserTasks } from '@/components/tasks/WaitingUserTasks';
import { useLang, useT, type Translations } from '@/i18n';
import { noticeText, useNoticeAction, useNotices, useNoticeSummary, type NoticeItem, type NoticeSummary } from '@/api/notices';
import { formatDateTime } from '@/lib/datetime';
import { withParam } from '@/lib/searchParams';
import { cn } from '@/lib/utils';
import { useBriefings, useResolveBriefing, useDismissBriefing } from '@/api/briefings';
import type { Briefing, BriefingStatus } from '@/api/briefings';
import { useProjects } from '@/api/projects';

type View = 'notices' | 'decisions' | 'tasks';
const VIEWS: View[] = ['notices', 'decisions', 'tasks'];
const ALL = '__all__';

/** A decision's urgency on the scale a task's priority uses: urgent reads as a critical task. */
const URGENCY_LEVEL: Record<string, Level> = { high: 'critical', medium: 'medium', low: 'low' };
const KIND_TONE: Record<string, string> = { action: 'warn', decision: 'warn', blocked: 'bad', done: 'ok', status: 'mute' };

/** What the page lists when the address names nothing: the first kind that has something waiting. */
function firstWaiting(summary: NoticeSummary): View {
  if (summary.notices > 0) return 'notices';
  if (summary.briefings > 0) return 'decisions';
  return summary.tasks > 0 ? 'tasks' : 'notices';
}

/**
 * The view the page opens on when the address names none: chosen once, from the first figures that
 * load, and kept. A later refresh never moves the user off the list they are reading or writing in;
 * until figures load (a failure is no figures), nothing is listed on a guess.
 */
function useDefaultView(figures: NoticeSummary | undefined): View | null {
  const [chosen, setChosen] = useState<View | null>(null);
  if (chosen === null && figures) {
    const first = firstWaiting(figures);
    setChosen(first);
    return first;
  }
  return chosen;
}

function reason(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/** A decision: what it asks, the options and the recommendation, and what was decided. */
function BriefingRow({ briefing, projectName, onResolve, onDismiss, dismissing, t }: {
  briefing: Briefing;
  projectName?: string;
  onResolve: (b: Briefing) => void;
  onDismiss: (b: Briefing) => void;
  dismissing: boolean;
  t: Translations['briefings'];
}) {
  return (
    <li className="d-list-item d-brief">
      <div className="d-brief-top">
        <strong>{briefing.title}</strong>
        {projectName && <span className="d-tag mute cut">{projectName}</span>}
        <LevelTag level={URGENCY_LEVEL[briefing.urgency]}
          word={t.urgency[briefing.urgency as keyof typeof t.urgency] ?? briefing.urgency} />
      </div>
      {(briefing.tags ?? []).length > 0 && (
        <p className="d-meta text-xs">{briefing.tags!.map((tag) => <span key={tag}>#{tag}</span>)}</p>
      )}
      {briefing.description && <p className="sub d-brief-text">{briefing.description}</p>}
      {briefing.options && <p className="d-brief-text"><b>{t.options}</b> {briefing.options}</p>}
      {briefing.recommendation && <p className="d-brief-text"><b>{t.recommendation}</b> {briefing.recommendation}</p>}
      {briefing.resolution && <p className="d-brief-text d-brief-done"><b>{t.resolution}</b> {briefing.resolution}</p>}
      {briefing.status === 'pending' && (
        <div className="d-acts-row">
          <button type="button" className="d-btn solid" onClick={() => onResolve(briefing)}>{t.resolve}</button>
          <button type="button" className="d-btn" disabled={dismissing} onClick={() => onDismiss(briefing)}>{t.dismiss}</button>
        </div>
      )}
    </li>
  );
}

/** Asks for the decision on one briefing; a refusal stays in the dialog with its reason. */
function ResolveDialog({ target, onClose, onResolved }: {
  target: Briefing | null;
  onClose: () => void;
  onResolved: () => void;
}) {
  const all = useT();
  const t = all.briefings;
  const [text, setText] = useState('');
  const resolve = useResolveBriefing();
  const confirm = () => {
    if (!target || !text.trim()) return;
    resolve.mutate({ id: target.id, resolution: text.trim() }, {
      onSuccess: () => {
        setText('');
        onResolved();
      },
    });
  };
  const close = () => {
    resolve.reset();
    setText('');
    onClose();
  };
  return (
    <Dialog open={!!target} onOpenChange={(open) => { if (!open) close(); }}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>{t.resolveDialogTitle}</DialogTitle>
          <DialogDescription>{target?.title}</DialogDescription>
        </DialogHeader>
        <div className="space-y-2">
          <Label htmlFor="resolution-input">{t.resolutionLabel}</Label>
          <Textarea id="resolution-input" placeholder={t.resolutionPlaceholder} value={text}
            onChange={(e) => setText(e.target.value)} rows={4} />
          {resolve.isError && (
            <p role="alert" className="text-sm text-destructive-ink">{all.common.submitFailed(resolve.error.message)}</p>
          )}
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={close}>{all.common.cancel}</Button>
          <Button onClick={confirm} disabled={!text.trim() || resolve.isPending}>
            {resolve.isPending ? all.common.submitting : t.confirmResolve}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function Decisions({ showToast }: { showToast: (message: string) => void }) {
  const all = useT();
  const t = all.briefings;
  const [showAuto, setShowAuto] = useState(false);
  const [project, setProject] = useState(ALL);
  const [status, setStatus] = useState<BriefingStatus>('pending');
  const [tag, setTag] = useState(ALL);
  const [resolveTarget, setResolveTarget] = useState<Briefing | null>(null);
  const [dismissError, setDismissError] = useState<string | null>(null);

  const { data: projectsData, error: projectsError } = useProjects();
  const projects = projectsData?.data ?? [];
  const { data, isLoading, error: briefingsError } = useBriefings(status, project === ALL ? undefined : project, undefined, !showAuto);
  const dismissMutation = useDismissBriefing();
  const items = data?.items ?? [];
  const error = briefingsError ?? projectsError;

  // Tag options come from the unfiltered result, so picking one never empties the picker. The
  // picked tag stays an option until the user picks another: a refresh or another status that no
  // longer has it lists nothing under it rather than quietly listing every tag. Same exact match
  // as the API's ?tag=.
  const tags = Array.from(new Set([...items.flatMap((b) => b.tags ?? []), ...(tag === ALL ? [] : [tag])])).sort();
  const briefings = tag === ALL ? items : items.filter((b) => (b.tags ?? []).includes(tag));
  const projectNames = new Map(projects.map((p) => [p.id, p.name]));
  const statuses: Array<[BriefingStatus, string]> = [
    ['pending', t.tabPending], ['resolved', t.tabResolved], ['dismissed', t.tabDismissed], ['expired', t.tabExpired],
  ];

  function dismiss(b: Briefing) {
    setDismissError(null);
    dismissMutation.mutate(b.id, {
      onSuccess: () => showToast(t.dismissed(b.title)),
      onError: (failure) => setDismissError(t.dismissFailed(reason(failure))),
    });
  }

  return (
    <section className="d-panel" aria-label={all.notices.tabDecisions}>
      <div className="d-bar">
        <nav className="d-faces" aria-label={t.statusLabel}>
          {statuses.map(([key, label]) => (
            <button key={key} type="button" className={cn('d-face', status === key && 'on')} aria-pressed={status === key}
              onClick={() => setStatus(key)}>{label}</button>
          ))}
        </nav>
        <Select value={project} onValueChange={(value) => setProject(value ?? ALL)}>
          <SelectTrigger size="sm" aria-label={all.common.allProjects}><SelectValue /></SelectTrigger>
          <SelectContent>
            <SelectItem value={ALL}>{all.common.allProjects}</SelectItem>
            {projects.map((p) => <SelectItem key={p.id} value={p.id}>{p.name}</SelectItem>)}
          </SelectContent>
        </Select>
        {tags.length > 0 && (
          <Select value={tag} onValueChange={(value) => setTag(value ?? ALL)}>
            <SelectTrigger size="sm" aria-label={t.allTags}><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value={ALL}>{t.allTags}</SelectItem>
              {tags.map((name) => <SelectItem key={name} value={name}>{name}</SelectItem>)}
            </SelectContent>
          </Select>
        )}
        <label className="d-meta d-switch end">
          <Switch checked={showAuto} onCheckedChange={(checked) => setShowAuto(checked)} />
          {t.showAuto}
        </label>
      </div>
      {dismissError && <p role="alert" className="d-trouble inline">{dismissError}</p>}
      {isLoading && <div className="d-rows">{[0, 1, 2].map((n) => <Skeleton key={n} className="h-16 w-full" />)}</div>}
      {!isLoading && error && <p role="alert" className="d-trouble inline">{all.common.loadFailed(error.message)}</p>}
      {!isLoading && !error && briefings.length === 0 && <p className="d-none">{t.noItems}</p>}
      {briefings.length > 0 && (
        <ul className="d-list">
          {briefings.map((b) => (
            <BriefingRow key={b.id} briefing={b} projectName={b.project_id ? projectNames.get(b.project_id) : undefined}
              onResolve={setResolveTarget} onDismiss={dismiss} dismissing={dismissMutation.isPending} t={t} />
          ))}
        </ul>
      )}
      <ResolveDialog target={resolveTarget} onClose={() => setResolveTarget(null)}
        onResolved={() => { setResolveTarget(null); showToast(t.resolved); }} />
    </section>
  );
}

/** A notice: what it says and its two answers; where it came from is folded under it. */
function NoticeRow({ notice, onAnswer, busy, t, details }: {
  notice: NoticeItem;
  onAnswer: (notice: NoticeItem, action: 'snooze' | 'clear') => void;
  busy: boolean;
  t: Translations['notices'];
  /** Names the fold of where the notice came from. */
  details: string;
}) {
  const delivery = notice.last_delivery;
  return (
    <li className="d-list-item d-brief">
      <div className="d-brief-top">
        {notice.kind && (
          <span className={cn('d-tag', KIND_TONE[notice.kind] ?? 'mute')} title={notice.design_number || notice.catalog_id}>
            {t.kind[notice.kind]}
          </span>
        )}
        <strong className="d-brief-text">{noticeText(notice.user_line)}</strong>
      </div>
      <p className="d-meta num text-xs">
        <span>{t.firstSeen} {formatDateTime(notice.first_seen_at)}</span>
        <span>{t.lastSeen} {formatDateTime(notice.last_seen_at)}</span>
      </p>
      <FoldBox section="notice-source" label={<span className="text-xs">{details}</span>}>
        <p className="d-meta d-fold-body text-xs">
          <span>{t.source}: {notice.source || '-'}</span>
          <span>{t.host}: {notice.host || t.hostAll}</span>
          {notice.folder && <span className="cut" title={notice.folder}>{t.folder}: {notice.folder}</span>}
          <span>{delivery
            ? t.lastDelivery(delivery.event, formatDateTime(delivery.emitted_at ?? delivery.claimed_at))
            : t.neverDelivered}</span>
        </p>
      </FoldBox>
      <div className="d-acts-row">
        <button type="button" className="d-btn" disabled={busy} onClick={() => onAnswer(notice, 'snooze')}>{t.snooze24}</button>
        <button type="button" className="d-btn" disabled={busy} onClick={() => onAnswer(notice, 'clear')}>{t.done}</button>
      </div>
    </li>
  );
}

function Notices({ showToast }: { showToast: (message: string) => void }) {
  const all = useT();
  const t = all.notices;
  // The same rows the rail's count includes: the server owns the rule.
  const lang = useLang();
  const waiting = useNotices({ status: 'waiting', language: lang });
  const action = useNoticeAction();
  const [failed, setFailed] = useState<string | null>(null);
  const items = waiting.data?.items ?? [];
  const answer = (notice: NoticeItem, kind: 'snooze' | 'clear') => {
    setFailed(null);
    action.mutate(kind === 'snooze' ? { key: notice.key, action: 'snooze', hours: 24 } : { key: notice.key, action: 'clear' }, {
      onSuccess: () => showToast(kind === 'snooze' ? all.briefings.snoozed : all.briefings.cleared),
      onError: (error) => setFailed(all.briefings.answerFailed(reason(error))),
    });
  };
  return (
    <section className="d-panel" aria-label={t.tabNotices}>
      {failed && <p role="alert" className="d-trouble inline">{failed}</p>}
      {waiting.isLoading && <div className="d-rows">{[0, 1, 2].map((n) => <Skeleton key={n} className="h-16 w-full" />)}</div>}
      {waiting.error && <p role="alert" className="d-trouble inline">{all.common.loadFailed(waiting.error.message)}</p>}
      {waiting.data && items.length === 0 && <p className="d-none">{t.noNotices}</p>}
      {items.length > 0 && (
        <ul className="d-list">{items.map((notice) => <NoticeRow key={notice.key} notice={notice} onAnswer={answer} busy={action.isPending} t={t} details={all.briefings.noticeDetails} />)}</ul>
      )}
      {waiting.data && waiting.data.total > items.length && (
        <p className="d-meta">{all.briefings.noticesShown(items.length, waiting.data.total)}</p>
      )}
    </section>
  );
}

/**
 * /briefings: what is waiting for the user, as the rail counts it: notices, decisions and tasks that
 * wait on them. The three figures pick which is listed; the choice is in the address.
 */
export function BriefingsPage() {
  const all = useT();
  const t = all.briefings;
  const lang = useLang();
  const summary = useNoticeSummary(lang);
  const [search, setSearch] = useSearchParams();
  const asked = search.get('view') as View | null;
  const fallback = useDefaultView(summary.data);
  const view: View | null = asked && VIEWS.includes(asked) ? asked : fallback;
  const { showToast, toastNode } = useToast();
  const counts = summary.data;
  return (
    <div className="d-page">
      {toastNode}
      <section className="d-panel" aria-label={t.title}>
        <Tally label={t.title} picked={view} onPick={(key) => setSearch(withParam('view', key), { replace: true })} items={[
          { key: 'notices', label: all.notices.tabNotices, value: counts ? counts.notices : null },
          { key: 'decisions', label: all.notices.tabDecisions, value: counts ? counts.briefings : null },
          { key: 'tasks', label: all.taskManage.waitingTitle, value: counts ? counts.tasks : null },
        ]} />
        {summary.error && <p role="alert" className="d-trouble inline">{all.common.loadFailed(reason(summary.error))}</p>}
      </section>
      {view === 'notices' && <Notices showToast={showToast} />}
      {view === 'decisions' && <Decisions showToast={showToast} />}
      {view === 'tasks' && <WaitingUserTasks />}
    </div>
  );
}
