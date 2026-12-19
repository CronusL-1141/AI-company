import { useCallback, useEffect, useRef } from 'react';
import useWebSocket from 'react-use-websocket';
import { focusManager, useQueryClient } from '@tanstack/react-query';
import { WS_URL } from '../api/client';
import { useWSStore } from '../stores/websocket';
import { EVENT_READERS, polls, PUSHED_FAMILIES, TABLE_READERS } from '../api/refreshRules';
import type { WSEvent } from '../types';

const REFRESH_TIMEOUT_MS = 30_000;

export function useRealtimeEvents() {
  const queryClient = useQueryClient();
  // Select the actions only: the layout must not render again for every event.
  const addEvent = useWSStore((state) => state.addEvent);
  const setConnected = useWSStore((state) => state.setConnected);
  const cutOff = useRef(false);
  const queue = useRef<{ add: (family: string, interval: number) => void; catchUp: () => void } | null>(null);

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

    /** Fetch all that waits now, however short a time ago it was last fetched. */
    function catchUp() {
      for (const family of pending.keys()) refreshedAt.delete(family);
      flush();
    }

    function add(family: string, interval: number) {
      pending.set(family, Math.min(pending.get(family) ?? interval, interval));
      schedule();
    }

    queue.current = { add, catchUp };
    // The same signal TanStack Query stops its polling on. This runs before its own
    // refetch on return, which then joins the requests started here.
    const unsubscribe = focusManager.subscribe((focused) => {
      if (focused) catchUp();
    });
    return () => {
      active = false;
      queue.current = null;
      unsubscribe();
      if (timer !== null) clearTimeout(timer);
      for (const deadline of deadlines.values()) clearTimeout(deadline);
      deadlines.clear();
      pending.clear();
    };
  }, [queryClient]);

  const refresh = useCallback((families: Record<string, number> = {}) => {
    for (const [family, interval] of Object.entries(families)) queue.current?.add(family, interval);
  }, []);

  const onMessage = useCallback(
    (event: MessageEvent) => {
      try {
        const raw = JSON.parse(event.data as string);
        if (raw.type === 'changed') {
          for (const table of raw.tables as string[]) refresh(TABLE_READERS[table]);
        }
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
        for (const [start, families] of Object.entries(EVENT_READERS)) {
          if (data.type.startsWith(start)) refresh(families);
        }
      } catch {
        // ignore malformed messages
      }
    },
    [addEvent, refresh],
  );

  const { readyState, sendJsonMessage } = useWebSocket(WS_URL, {
    onOpen: () => {
      setConnected(true);
      sendJsonMessage({ type: 'subscribe', channel: '*' });
      // Nobody told this page of the writes made while it was cut off: whatever keeps itself current is
      // read now, not at its next turn. What is pushed goes by the queue, what only polls at once; a
      // read made once on opening (usage) stays as read.
      if (cutOff.current) {
        Object.values(TABLE_READERS).forEach(refresh);
        queue.current?.catchUp();
        void queryClient.refetchQueries({
          type: 'active', predicate: (query) => !PUSHED_FAMILIES.has(String(query.queryKey[0])) && polls(query),
        });
      }
      cutOff.current = false;
    },
    onClose: () => {
      setConnected(false);
      cutOff.current = true;
    },
    onError: () => setConnected(false),
    onMessage,
    shouldReconnect: () => true,
    reconnectAttempts: 10,
    reconnectInterval: 3000,
  });

  return { readyState };
}
