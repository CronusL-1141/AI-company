import { useCallback, useEffect, useRef } from 'react';
import useWebSocket from 'react-use-websocket';
import { useQueryClient } from '@tanstack/react-query';
import { WS_URL } from '../api/client';
import { useWSStore } from '../stores/websocket';
import { TEAM_DASHBOARD_SUMMARY, TEAM_LIVE_AGENTS } from '../api/teamOverviewKeys';
import type { WSEvent } from '../types';

const REFRESH_TIMEOUT_MS = 30_000;
const TEAM_REFRESH_INTERVAL_MS = 3_000;

const MIN_REFRESH_INTERVAL_MS: Record<string, number> = {
  'project-task-wall': 3_000,
  [TEAM_DASHBOARD_SUMMARY]: TEAM_REFRESH_INTERVAL_MS,
  [TEAM_LIVE_AGENTS]: TEAM_REFRESH_INTERVAL_MS,
};

export function useRealtimeEvents() {
  const queryClient = useQueryClient();
  const { setConnected, addEvent } = useWSStore();
  const enqueue = useRef<((prefix: string, interval?: number) => void) | null>(null);

  useEffect(() => {
    const pending = new Map<string, number>();
    const inFlight = new Set<string>();
    const deadlines = new Map<string, ReturnType<typeof setTimeout>>();
    // Refresh targets waiting out their minimum interval.
    const cooling = new Map<string, ReturnType<typeof setTimeout>>();
    let timer: ReturnType<typeof setTimeout> | null = null;
    let active = true;

    function canRefresh(key: string, interval: number) {
      return !inFlight.has(key) && (!interval || !cooling.has(key));
    }

    function schedule() {
      if (!active || timer !== null) return;
      if (![...pending].some(([key, interval]) => canRefresh(key, interval))) return;
      // Do not extend this window when more events arrive.
      timer = setTimeout(flush, 200);
    }

    function flush() {
      timer = null;
      for (const [key, interval] of pending) {
        if (!canRefresh(key, interval)) continue;
        if (interval) {
          cooling.set(key, setTimeout(() => {
            cooling.delete(key);
            schedule();
          }, interval));
        }
        const filters = { queryKey: [key] };
        // A request started before this event may return an older snapshot.
        // Keep it dirty and refetch once it settles, without cancelling it.
        if (!queryClient.isFetching({ ...filters, type: 'active' })) pending.delete(key);
        inFlight.add(key);
        let finished = false;
        const settled = () => {
          if (finished) return;
          finished = true;
          clearTimeout(deadlines.get(key));
          deadlines.delete(key);
          inFlight.delete(key);
          schedule();
        };
        const refresh = queryClient.invalidateQueries(filters, { cancelRefetch: false });
        const captured = queryClient.getQueryCache().findAll({ ...filters, type: 'active' })
          .filter((query) => query.state.fetchStatus === 'fetching')
          .map((query) => ({ query, promise: query.promise }));
        deadlines.set(key, setTimeout(() => {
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
        void refresh.then(settled, settled);
      }
    }

    enqueue.current = (prefix, interval = MIN_REFRESH_INTERVAL_MS[prefix] ?? 0) => {
      // Explicit team changes can satisfy a queued CC refresh sooner.
      pending.set(prefix, Math.min(pending.get(prefix) ?? interval, interval));
      schedule();
    };
    return () => {
      active = false;
      enqueue.current = null;
      if (timer !== null) clearTimeout(timer);
      for (const deadline of deadlines.values()) clearTimeout(deadline);
      deadlines.clear();
      for (const cool of cooling.values()) clearTimeout(cool);
      cooling.clear();
      pending.clear();
    };
  }, [queryClient]);

  const invalidate = useCallback((prefix: string, interval?: number) => {
    enqueue.current?.(prefix, interval);
  }, []);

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

        // Invalidate relevant queries based on event type
        // Note: invalidateQueries matches by prefix, so ['teams'] matches
        // ['teams'], ['teams', id], ['teams', id, 'agents'], etc.
        const t = data.type;
        if (t.startsWith('team')) {
          invalidate('teams');
          invalidate(TEAM_DASHBOARD_SUMMARY);
          invalidate(TEAM_LIVE_AGENTS);
        }
        if (t.startsWith('task')) {
          // useTasks uses ['teams', teamId, 'tasks'] — covered by ['teams'] invalidation
          // but also need standalone task queries and task-wall
          invalidate('teams');
          invalidate('tasks');
          invalidate('task-wall');
          invalidate('project-task-wall');
          invalidate(TEAM_DASHBOARD_SUMMARY);
        }
        if (t.startsWith('agent')) {
          // useAgents uses ['teams', teamId, 'agents'] — covered by ['teams']
          invalidate('teams');
          invalidate('activities');
          invalidate(TEAM_DASHBOARD_SUMMARY);
          invalidate(TEAM_LIVE_AGENTS);
        }
        if (t.startsWith('meeting')) {
          invalidate('meetings');
        }
        if (t.startsWith('workflow')) {
          // workflow.planned/started/completed → 失效运行列表与详情（前缀匹配）
          invalidate('workflows');
        }
        if (t.startsWith('project')) {
          invalidate('projects');
          invalidate('project-task-wall');
        }
        if (t.startsWith('cc.')) {
          invalidate('teams', TEAM_REFRESH_INTERVAL_MS);
          invalidate(TEAM_DASHBOARD_SUMMARY);
          invalidate(TEAM_LIVE_AGENTS);
          invalidate('activities');
        }
        // 所有事件都应刷新事件列表
        invalidate('events');
      } catch {
        // ignore malformed messages
      }
    },
    [invalidate, addEvent],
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
