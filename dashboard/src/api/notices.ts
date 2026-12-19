import { useQuery, useMutation, useQueryClient, type QueryClient, type QueryKey } from '@tanstack/react-query';
import { apiFetch } from './client';
import { WAITING_USER_KEY } from './tasks';

// User notices (docs/user-notice-design.md §5.10): the lines OS shows the user
// in the terminal, kept in the API ledger so the Dashboard can show them too.

export type NoticeKind = 'status' | 'action' | 'decision' | 'blocked' | 'done';
export type NoticeStatus = 'active' | 'cleared' | 'dismissed' | 'snoozed' | 'expired';

export interface NoticeDelivery {
  host: 'cc' | 'codex';
  session_id: string;
  event: string;
  channel_reliable: boolean;
  language: string;
  claimed_at: string;
  emitted_at?: string | null;
  confirmed_at?: string | null;
  refired_at?: string | null;
  lost_at?: string | null;
}

export interface NoticeItem {
  key: string;
  catalog_id: string;
  design_number: string;
  kind: NoticeKind | '';
  color: string;
  severity: 'info' | 'action' | 'block' | '';
  status: NoticeStatus;
  variant: string;
  user_line: string;
  action: string;
  project_id: string;
  /** The folder a folder-scoped notice is about (E07, E33); "" otherwise. */
  folder?: string;
  session_id: string;
  host: '' | 'cc' | 'codex';
  source: string;
  first_seen_at: string;
  last_seen_at: string;
  cleared_at: string | null;
  snoozed_until: string | null;
  last_delivery: NoticeDelivery | null;
}

export interface NoticeListResponse {
  items: NoticeItem[];
  total: number;
  limit: number;
  offset: number;
  language: string;
}

export interface NoticeSummary {
  notices: number;
  briefings: number;
  tasks: number;
  total: number;
  /** Waiting items represented by top; an E08 notice can aggregate several. */
  top_count: number;
  /** Waiting items not represented by top. */
  others: number;
  top: NoticeItem | null;
  language: string;
}

export const NOTICE_PREFIX = '[AI Team OS] ';

/** The line without the terminal prefix (the Dashboard already says who is talking). */
export function noticeText(line: string): string {
  return line.startsWith(NOTICE_PREFIX) ? line.slice(NOTICE_PREFIX.length) : line;
}

export function noticeSummaryPath(language: string): string {
  return `/api/notices/summary?language=${encodeURIComponent(language)}`;
}

export interface NoticeListQuery {
  /** 'waiting': what waits on the user, the rows the summary counts (the rule lives on the server). */
  status?: 'waiting' | 'active' | 'all' | 'cleared' | 'dismissed' | 'snoozed' | 'expired';
  language: string;
  limit?: number;
}

export function noticeListPath(query: NoticeListQuery): string {
  const params = new URLSearchParams();
  params.set('status', query.status ?? 'active');
  params.set('language', query.language);
  params.set('limit', String(query.limit ?? 50));
  return `/api/notices?${params.toString()}`;
}

/**
 * What a card or the banner can do with a notice. Clearing marks it done; a
 * later hit brings it back if it is not.
 */
export type NoticeAction = 'snooze' | 'clear';

/** Notice keys can hold folder paths: keep the ":" separators, escape the rest. */
export function noticeActionPath(key: string, action: NoticeAction, hours?: number): string {
  const encoded = key.split(':').map(encodeURIComponent).join(':');
  return action === 'snooze'
    ? `/api/notices/${encoded}/snooze?hours=${hours ?? 24}`
    : `/api/notices/${encoded}/${action}`;
}

// The banner, the sidebar badge and the overview card share one query. It is fetched again
// with the lists it counts (api/refreshRules.ts), so a count and its list change together.
export function useNoticeSummary(language: string) {
  return useQuery({
    queryKey: ['notices', 'summary', language],
    queryFn: () => apiFetch<NoticeSummary>(noticeSummaryPath(language)),
  });
}

// The lists the summary counts: the pending page's three, by query key prefix.
const COUNTED_LISTS: QueryKey[] = [['notices', 'list'], ['briefings'], WAITING_USER_KEY];

/**
 * A count and its list change together. Writes of this service refresh both (refreshRules.ts);
 * what no message brings (a snooze running out, another process's write) the summary's poll
 * finds first, so any answer of it with other counts fetches the counted lists again.
 */
export function followWaitingCounts(client: QueryClient) {
  const seen = new Map<string, string>();
  return client.getQueryCache().subscribe((event) => {
    if (event.type !== 'updated' || event.action.type !== 'success') return;
    const { queryKey, queryHash, state } = event.query;
    if (queryKey[0] !== 'notices' || queryKey[1] !== 'summary') return;
    const { notices, briefings, tasks } = state.data as NoticeSummary;
    const counts = `${notices} ${briefings} ${tasks}`;
    const before = seen.get(queryHash);
    seen.set(queryHash, counts);
    if (before === undefined || before === counts) return;
    for (const queryKey of COUNTED_LISTS) void client.invalidateQueries({ queryKey });
  });
}

export function useNotices(query: NoticeListQuery) {
  return useQuery({
    queryKey: ['notices', 'list', query],
    queryFn: () => apiFetch<NoticeListResponse>(noticeListPath(query)),
  });
}

export function useNoticeAction() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ key, action, hours }: { key: string; action: NoticeAction; hours?: number }) =>
      apiFetch<NoticeItem>(noticeActionPath(key, action, hours), { method: 'POST' }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ['notices'] });
    },
  });
}
