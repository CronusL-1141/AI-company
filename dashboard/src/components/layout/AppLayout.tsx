import { Suspense } from 'react';
import { Outlet } from 'react-router-dom';
import { SidebarProvider, SidebarInset } from '@/components/ui/sidebar';
import { AppSidebar } from './AppSidebar';
import { Header } from './Header';
import { NoticeBanner } from './NoticeBanner';
import { Loading } from '@/components/shared/Loading';
import { useRealtimeEvents } from '@/hooks/useRealtimeEvents';

export function AppLayout() {
  // Connect WebSocket at layout level so it persists across page navigations
  useRealtimeEvents();

  return (
    <SidebarProvider>
      <AppSidebar />
      <SidebarInset>
        <Header />
        <NoticeBanner />
        <main className="flex-1 overflow-auto p-6">
          {/* Pages load their code when first opened (App.tsx). */}
          <Suspense fallback={<Loading />}>
            <Outlet />
          </Suspense>
        </main>
      </SidebarInset>
    </SidebarProvider>
  );
}
