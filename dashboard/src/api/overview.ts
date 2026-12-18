import { useQuery } from '@tanstack/react-query';
import { apiFetch } from './client';
import { OVERVIEW } from './overviewKeys';

export interface OverviewTask {
  id: string;
  project_id: string;
  title: string;
}

export interface OverviewBlockedTask extends OverviewTask {
  /** What it waits on, else its status note; empty: none recorded. */
  reason: string;
  blocked_days: number;
}

export interface OverviewDoneTask extends OverviewTask {
  completed_at: string;
}

/** Counts are null when the tasks could not be read, never 0. */
export interface OverviewProject {
  project_id: string;
  name: string;
  completed_7d: number | null;
  running: number | null;
  blocked: number | null;
  pending: number | null;
}

export interface OverviewSession {
  session_id: string;
  project_id: string;
  harness: string | null;
  title: string | null;
  started_at: string | null;
  last_active_at: string | null;
  /** The leader seen last: its calls are the session's own steps. */
  leader_id: string | null;
  /** Null: no call seen within the live window. */
  last_tool: string | null;
  last_tool_running: boolean;
  /** Null: its lanes could not be read. */
  subagents_running: number | null;
  subagents_done: number | null;
  /** Where it last wrote a file; only looked for when it has no title. */
  folder: string | null;
}

/** A part the service could not read is null, never empty. */
export interface Overview {
  as_of: string;
  projects: OverviewProject[];
  sessions: OverviewSession[] | null;
  /** False: a source of the sessions was not read, so some may be missing. */
  sessions_complete: boolean;
  blocked: OverviewBlockedTask[] | null;
  next: OverviewTask[] | null;
  done: OverviewDoneTask[] | null;
}

/** Refreshed by the pushes of what it reads (refreshRules), and kept through an outage. */
export function useOverview(enabled = true) {
  return useQuery({
    queryKey: [OVERVIEW],
    queryFn: ({ signal }) => apiFetch<Overview>('/api/overview', { signal }),
    enabled,
  });
}
