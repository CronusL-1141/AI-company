import { useCallback, useEffect, useRef } from 'react';
import useWebSocket from 'react-use-websocket';
import { focusManager, useQueryClient } from '@tanstack/react-query';
import { WS_URL } from '../api/client';
import { useWSStore } from '../stores/websocket';
import { TEAM_DASHBOARD_SUMMARY, TEAM_LIVE_AGENTS } from '../api/teamOverviewKeys';
import type { WSEvent } from '../types';

const REFRESH_TIMEOUT_MS = 30_000;

/** Shortest time between two refreshes of the same queries, by what asks for the second one. */
const STATE_CHANGE_MS = 3_000;
// Tool calls never stop while a session works, and change little more than a time or a count.
const TOOL_CALL_MS = 20_000;
const TOOL_CALL_WATCHED_MS = 5_000; // what people watch live; its answers are a few KB

/**
 * The query families (first element of the query key; invalidateQueries matches by
 * prefix) an event refreshes, and the interval it accepts between refreshes. An event
 * follows every rule its type starts with.
 */
const REFRESH_RULES: Array<{ on: string; refresh: Record<string, number> }> = [
  {
    on: 'team',
    refresh: {
      teams: STATE_CHANGE_MS, 'team-names': STATE_CHANGE_MS,
      [TEAM_DASHBOARD_SUMMARY]: STATE_CHANGE_MS, [TEAM_LIVE_AGENTS]: STATE_CHANGE_MS,
    },
  },
  {
    on: 'task',
    refresh: {
      tasks: STATE_CHANGE_MS, 'task-wall': STATE_CHANGE_MS, 'project-task-wall': STATE_CHANGE_MS,
      [TEAM_DASHBOARD_SUMMARY]: STATE_CHANGE_MS,
    },
  },
  { on: 'task.fail', refresh: { 'failure-events': STATE_CHANGE_MS } },
  {
    on: 'agent',
    refresh: {
      teams: STATE_CHANGE_MS, activities: STATE_CHANGE_MS,
      [TEAM_DASHBOARD_SUMMARY]: STATE_CHANGE_MS, [TEAM_LIVE_AGENTS]: STATE_CHANGE_MS,
    },
  },
  { on: 'decision', refresh: { decisions: STATE_CHANGE_MS } },
  { on: 'meeting', refresh: { meetings: STATE_CHANGE_MS } },
  { on: 'workflow', refresh: { workflows: STATE_CHANGE_MS } },
  { on: 'project', refresh: { projects: STATE_CHANGE_MS, 'project-task-wall': STATE_CHANGE_MS } },
  {
    // Also the only sign of a workflow team's new member (it has no agent event of its own).
    on: 'cc.',
    refresh: {
      teams: TOOL_CALL_MS, activities: TOOL_CALL_WATCHED_MS,
      [TEAM_DASHBOARD_SUMMARY]: TOOL_CALL_MS, [TEAM_LIVE_AGENTS]: TOOL_CALL_WATCHED_MS,
    },
  },
  { on: '', refresh: { events: TOOL_CALL_MS } },
];

export function useRealtimeEvents() {
  const queryClient = useQueryClient();
  // Select the actions only: the layout must not render again for every event.
  const addEvent = useWSStore((state) => state.addEvent);
  const setConnected = useWSStore((state) => state.setConnected);
  const enqueue = useRef<((family: string, interval: number) => void) | null>(null);

  useEffect(() => {
    // Family -> the shortest interval any waiting event accepts.
    const pending = new Map<string, number>();
    const inFlight = new Set<string>();
    const refreshedAt = new Map<string, number>();
    const deadlines = new Map<string, ReturnType<typeof setTimeout>>();
    let timer: ReturnType<typeof setTimeout> | null = null;
    let timerDue = 0;
    let active = true;

    /** When the family may be fetched again; 0: now. */
    function dueAt(family: string, interval: number) {
      const last = refreshedAt.get(family);
      return last === undefined ? 0 : last + interval;
    }

    function schedule() {
      // Nobody sees a hidden page: what is waiting is fetched once, on return.
      if (!active || !focusManager.isFocused()) return;
      const waiting = [...pending].filter(([family]) => !inFlight.has(family)).map((entry) => dueAt(...entry));
      if (waiting.length === 0) return;
      // Events of one burst share a refresh; more of them do not postpone it.
      const due = Math.max(Math.min(...waiting), Date.now() + 200);
      if (timer !== null) {
        if (timerDue <= due) return;
        clearTimeout(timer);
      }
      timerDue = due;
      timer = setTimeout(flush, due - Date.now());
    }

    function flush() {
      if (timer !== null) clearTimeout(timer);
      timer = null;
      if (!focusManager.isFocused()) return;
      for (const [family, interval] of pending) {
        if (!inFlight.has(family) && dueAt(family, interval) <= Date.now()) refresh(family);
      }
      schedule();
    }

    function refresh(family: string) {
      const filters = { queryKey: [family] };
      refreshedAt.set(family, Date.now());
      // A request started before this event may return an older snapshot.
      // Keep it dirty and refetch once it settles, without cancelling it.
      if (!queryClient.isFetching({ ...filters, type: 'active' })) pending.delete(family);
      inFlight.add(family);
      let finished = false;
      const settled = () => {
        if (finished) return;
        finished = true;
        clearTimeout(deadlines.get(family));
        deadlines.delete(family);
        inFlight.delete(family);
        schedule();
      };
      const refetch = queryClient.invalidateQueries(filters, { cancelRefetch: false });
      const captured = queryClient.getQueryCache().findAll({ ...filters, type: 'active' })
        .filter((query) => query.state.fetchStatus === 'fetching')
        .map((query) => ({ query, promise: query.promise }));
      deadlines.set(family, setTimeout(() => {
        if (active && !finished) {
          for (const { query, promise } of captured) {
            // A newer request on the same key must not be cancelled by this deadline.
            if (promise && query.promise === promise && query.state.fetchStatus === 'fetching') {
              void query.cancel({ silent: true, revert: true });
            }
          }
        }
        settled();
      }, REFRESH_TIMEOUT_MS));
      void refetch.then(settled, settled);
    }

    enqueue.current = (family, interval) => {
      pending.set(family, Math.min(pending.get(family) ?? interval, interval));
      schedule();
    };
    // The same signal TanStack Query stops its polling on. This runs before its own
    // refetch on return, which then joins the requests started here.
    const unsubscribe = focusManager.subscribe((focused) => {
      if (focused) flush();
    });
    return () => {
      active = false;
      enqueue.current = null;
      unsubscribe();
      if (timer !== null) clearTimeout(timer);
      for (const deadline of deadlines.values()) clearTimeout(deadline);
      deadlines.clear();
      pending.clear();
    };
  }, [queryClient]);

  const onMessage = useCallback(
    (event: MessageEvent) => {
      try {
        const raw = JSON.parse(event.data as string);

        // 跳过非事件消息（如ack）
        if (raw.type !== 'event') return;

        // 用 event_type 作为实际类型
        const data: WSEvent = {
          type: raw.event_type ?? raw.type,
          source: raw.channel ?? '',
          data: raw.data ?? {},
          timestamp: raw.timestamp ?? '',
        };
        addEvent(data);

        for (const { on, refresh } of REFRESH_RULES) {
          if (!data.type.startsWith(on)) continue;
          for (const [family, interval] of Object.entries(refresh)) enqueue.current?.(family, interval);
        }
      } catch {
        // ignore malformed messages
      }
    },
    [addEvent],
  );

  const { readyState, sendJsonMessage } = useWebSocket(WS_URL, {
    onOpen: () => {
      setConnected(true);
      sendJsonMessage({ type: 'subscribe', channel: '*' });
    },
    onClose: () => setConnected(false),
    onError: () => setConnected(false),
    onMessage,
    shouldReconnect: () => true,
    reconnectAttempts: 10,
    reconnectInterval: 3000,
  });

  return { readyState };
}
