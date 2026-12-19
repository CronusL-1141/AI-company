/** What the watch desk draws from one overview answer: pure, so the rail, the board and the tests agree. */
import type { Overview, OverviewSession } from '@/api/overview';
import type { Translations } from '@/i18n';
import { calendarDaysAgo, formatTime, serverTimeMs } from '@/lib/datetime';

type Desk = Translations['desk'];

/** A picked session or project, as the address keeps it. */
/** What the overview shows on its right: a project, its sessions at work in it. */
export type Selection = { kind: 'project'; id: string } | null;

/** What an address asks for: a project, or (an older link) a session, which opens its project. */
export type Asked = Selection | { kind: 'session'; id: string };

export interface RunGroups {
  /** Projects with a session at work, in the order of the project list, each with its sessions. */
  busy: { projectId: string; sessions: OverviewSession[] }[];
  /** The others, in the same order. */
  quiet: string[];
}

export function groupRuns(overview: Overview): RunGroups {
  const sessions = overview.sessions ?? [];
  const busy = overview.projects
    .map((project) => ({ projectId: project.project_id, sessions: sessions.filter((s) => s.project_id === project.project_id) }))
    .filter((group) => group.sessions.length > 0);
  const working = new Set(busy.map((group) => group.projectId));
  return { busy, quiet: overview.projects.map((p) => p.project_id).filter((id) => !working.has(id)) };
}

/** Whether the sessions at work are known: an answer without them, or an empty one from incomplete sources, is not. */
export function sessionsKnown(overview: Overview): boolean {
  return overview.sessions !== null && (overview.sessions.length > 0 || overview.sessions_complete);
}

/** More sessions than this and the rail draws each on one line. */
export const DENSE_AFTER = 8;

/** What is open on the right: the address's pick when it is still there; on a wide window, else the first session. */
export function picked(overview: Overview, asked: Asked, narrow: boolean): Selection {
  // An address that names a session (an older link) opens the project it works in.
  const id = asked?.kind === 'session' ? overview.sessions?.find((s) => s.session_id === asked.id)?.project_id : asked?.id;
  if (id && overview.projects.some((p) => p.project_id === id)) return { kind: 'project', id };
  if (narrow) return null;
  const first = groupRuns(overview).busy[0];
  return first ? { kind: 'project', id: first.projectId } : null;
}

export function pickFromSearch(search: URLSearchParams): Asked {
  const session = search.get('session');
  if (session) return { kind: 'session', id: session };
  const project = search.get('project');
  return project ? { kind: 'project', id: project } : null;
}

export function pickHref(pick: NonNullable<Selection>): string {
  return `/?${new URLSearchParams({ [pick.kind]: pick.id })}`;
}

/** A tool call in plain words. */
export type Doing = keyof Desk['doing'];

const TOOL_DOING: [RegExp, Doing][] = [
  [/^(Write|Edit|MultiEdit|NotebookEdit|apply_patch)$/, 'edit'],
  [/^(Bash|exec_command|shell|local_shell|BashOutput|KillShell)$/, 'run'],
  [/^(Read|Grep|Glob|LS|view_image)$/, 'read'],
  [/^(WebFetch|WebSearch|web_search)$/, 'look'],
  [/^(Agent|Task|collaborationspawn_agent)$/, 'dispatch'],
];

export function toolDoing(tool: string | null): Doing {
  return TOOL_DOING.find(([pattern]) => tool && pattern.test(tool))?.[1] ?? 'work';
}

/** What a session is doing, in a few words: its helpers when it has any at work, else its latest call. */
export function sessionDoing(session: Pick<OverviewSession, 'subagents_running' | 'last_tool'>, desk: Desk): string {
  if (session.subagents_running) return desk.helpers(session.subagents_running);
  return desk.doing[toolDoing(session.last_tool)];
}

/** A length of time as the desk says it: just now, minutes, hours, days. */
export function span(ms: number, desk: Desk): string {
  const minutes = Math.floor(ms / 60_000);
  if (!Number.isFinite(minutes) || minutes < 1) return desk.span.now;
  if (minutes < 60) return desk.span.minutes(minutes);
  if (minutes < 1440) return desk.span.hours(Math.floor(minutes / 60));
  return desk.span.days(Math.floor(minutes / 1440));
}

/** How long a session has been open; null when its start is not known. */
export function sinceStart(session: Pick<OverviewSession, 'started_at'>, now: number, desk: Desk): string | null {
  const started = serverTimeMs(session.started_at);
  return Number.isFinite(started) ? span(now - started, desk) : null;
}

/** A clock time on the desk, 24-hour, in the reader's zone. */
export function clockTime(value: string | null): string {
  return formatTime(value, { hour: '2-digit', minute: '2-digit', hour12: false });
}

/** A date without a time of day: a day on a calendar, not an instant. */
const DAY_ONLY = /^\d{4}-\d{2}-\d{2}$/;

/**
 * How long ago, for things that finished: "just now", "yesterday", "3 hours ago". A date without a time
 * is counted in days of this computer's calendar ("today", "yesterday", "3 days ago"), never in hours.
 */
export function ago(at: string | null, now: number, desk: Desk): string {
  if (at && DAY_ONLY.test(at)) return daysAgo(calendarDaysAgo(at, now), desk);
  const ms = now - serverTimeMs(at);
  if (!Number.isFinite(ms)) return '';
  const minutes = ms / 60_000;
  if (minutes < 1) return desk.span.now;
  if (minutes >= 1440 && minutes < 2880) return desk.yesterday;
  return desk.ago(span(ms, desk));
}

/** Whole days back on the calendar; a day ahead of this computer's (a service in a later zone) is today, as an instant ahead is just now. */
function daysAgo(days: number, desk: Desk): string {
  if (!Number.isFinite(days)) return '';
  if (days <= 0) return desk.today;
  return days === 1 ? desk.yesterday : desk.ago(desk.span.days(days));
}

/** The four task figures of a project, in the order the desk draws them; null ones were not read. */
export function figures(overview: Overview, projectId: string) {
  const project = overview.projects.find((p) => p.project_id === projectId);
  return {
    done: project?.completed_7d ?? null,
    doing: project?.running ?? null,
    stuck: project?.blocked ?? null,
    todo: project?.pending ?? null,
  };
}
