import { Suspense, useEffect, useRef } from 'react';
import { Outlet, useLocation } from 'react-router-dom';
import { useQueryClient } from '@tanstack/react-query';
import { Unplug } from 'lucide-react';
import { OVERVIEW } from '@/api/overviewKeys';
import '@/components/desk/desk.css';
import { clockTime } from '@/components/desk/deskModel';
import { useDeskOverview } from '@/components/desk/useDeskOverview';
import { Loading } from '@/components/shared/Loading';
import { useMedia, PHONE, useSystemScheme } from '@/hooks/useMedia';
import { useRealtimeEvents } from '@/hooks/useRealtimeEvents';
import { useT } from '@/i18n';
import { epochMsToIso } from '@/lib/datetime';
import { cn } from '@/lib/utils';
import { useWSStore } from '@/stores/websocket';
import { DeskRail, DeskTabbar } from './DeskRail';
import { Header } from './Header';
import { NoticeBanner } from './NoticeBanner';

/** Whether the service stopped answering: the last overview request failed. What it showed stays. */
function useLost() {
  const overview = useDeskOverview();
  const client = useQueryClient();
  const connected = useWSStore((state) => state.connected);
  const wasConnected = useRef(false);
  // A closed connection is the first sign: ask now instead of at the next poll.
  useEffect(() => {
    if (wasConnected.current && !connected) void client.refetchQueries({ queryKey: [OVERVIEW] });
    wasConnected.current = connected;
  }, [client, connected]);
  return {
    lost: overview.isError,
    shownAt: overview.data ? overview.dataUpdatedAt : null,
    retry: () => void client.refetchQueries({ type: 'active' }),
  };
}

function Trouble({ shownAt, retry }: { shownAt: number | null; retry: () => void }) {
  const desk = useT().desk;
  return (
    <div className="d-trouble" role="alert">
      <Unplug className="d-ic" aria-hidden="true" />
      <span>{shownAt === null ? desk.unreachable : desk.lost(clockTime(epochMsToIso(shownAt)))}</span>
      <button type="button" className="d-btn" onClick={retry}>{desk.retry}</button>
    </div>
  );
}

/** The frame of every page: the side rail (a tab bar on a phone) and the sheet the page sits on. */
export function AppLayout() {
  // Connect WebSocket at layout level so it persists across page navigations
  useRealtimeEvents();
  const scheme = useSystemScheme();
  const phone = useMedia(PHONE);
  const { pathname } = useLocation();
  const { lost, shownAt, retry } = useLost();
  // The overview is built on the desk's colours; the other pages are light until theirs are semantic.
  const atOverview = pathname === '/';
  return (
    <div className={cn('desk', lost && 'off')} data-scheme={scheme}>
      {!phone && <DeskRail />}
      <section className={cn('d-sheet', atOverview && 'measured')} data-scheme={atOverview ? scheme : 'light'}>
        <Header />
        <NoticeBanner />
        {lost && <Trouble shownAt={shownAt} retry={retry} />}
        <main className="d-scroll">
          {/* Pages load their code when first opened (App.tsx). */}
          <Suspense fallback={<Loading />}>
            <Outlet />
          </Suspense>
        </main>
      </section>
      {phone && <DeskTabbar />}
    </div>
  );
}
