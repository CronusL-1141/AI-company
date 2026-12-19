import { lazy, type ComponentType } from 'react';
import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { AppLayout } from '@/components/layout/AppLayout';
import { ErrorBoundary } from '@/components/shared/ErrorBoundary';
import { NeedsCurrentService } from '@/components/shared/NeedsCurrentService';
import { NotFoundPage } from '@/components/shared/NotFoundPage';
import { useLanguage, LanguageContext } from '@/i18n';
import { prefetchApiVersion } from '@/api/health';
import { pollPushedQueries } from '@/api/refreshRules';
import { followWaitingCounts } from '@/api/notices';
import { ProjectProvider } from '@/context/ProjectContext';
import { useFollowScheme } from '@/hooks/useScheme';

/** A page whose code loads when it is first opened. */
function page<Name extends string>(load: () => Promise<Record<Name, ComponentType>>, name: Name) {
  return lazy(async () => ({ default: (await load())[name] }));
}

const DashboardPage = page(() => import('@/pages/DashboardPage'), 'DashboardPage');
const ProjectsPage = page(() => import('@/pages/ProjectsPage'), 'ProjectsPage');
const ProjectDetailPage = page(() => import('@/pages/ProjectDetailPage'), 'ProjectDetailPage');
const SessionLanesPage = page(() => import('@/pages/SessionLanesPage'), 'SessionLanesPage');
const TasksPage = page(() => import('@/pages/TasksPage'), 'TasksPage');
const EventsPage = page(() => import('@/pages/EventsPage'), 'EventsPage');
const MeetingsPage = page(() => import('@/pages/MeetingsPage'), 'MeetingsPage');
const MeetingDetailPage = page(() => import('@/pages/MeetingDetailPage'), 'MeetingDetailPage');
const SettingsPage = page(() => import('@/pages/SettingsPage'), 'SettingsPage');
const AnalyticsPage = page(() => import('@/pages/AnalyticsPage'), 'AnalyticsPage');
const ReportsPage = page(() => import('@/pages/ReportsPage'), 'ReportsPage');
const AgentsPage = page(() => import('@/pages/AgentsPage'), 'AgentsPage');
const AgentLivePage = page(() => import('@/pages/AgentLivePage'), 'AgentLivePage');
const BriefingsPage = page(() => import('@/pages/BriefingsPage'), 'BriefingsPage');
const WorkflowsPage = page(() => import('@/pages/WorkflowsPage'), 'WorkflowsPage');
const WorkflowDetailPage = page(() => import('@/pages/WorkflowsPage'), 'WorkflowDetailPage');
const FailuresPage = page(() => import('@/pages/FailuresPage'), 'FailuresPage');
const PromptsPage = page(() => import('@/pages/PromptsPage'), 'PromptsPage');
const EcosystemListPage = page(() => import('@/pages/EcosystemListPage'), 'EcosystemListPage');
const EcosystemDetailPage = page(() => import('@/pages/EcosystemDetailPage'), 'EcosystemDetailPage');
const EcosystemResearchPage = page(() => import('@/pages/EcosystemResearchPage'), 'EcosystemResearchPage');
const EcosystemBatchesPage = page(() => import('@/pages/EcosystemBatchesPage'), 'EcosystemBatchesPage');
const EcosystemBatchDetailPage = page(() => import('@/pages/EcosystemBatchDetailPage'), 'EcosystemBatchDetailPage');
const UsageOverviewPage = page(() => import('@/pages/UsageOverviewPage'), 'UsageOverviewPage');
const AccountUsagePage = page(() => import('@/pages/AccountUsagePage'), 'AccountUsagePage');
const WorkflowAssetsPage = page(() => import('@/pages/WorkflowAssetsPage'), 'WorkflowAssetsPage');

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 30_000,
      retry: 1,
    },
  },
});

pollPushedQueries(queryClient);
followWaitingCounts(queryClient);
void prefetchApiVersion(queryClient);

function AppWithLanguage() {
  const language = useLanguage();
  useFollowScheme();
  return (
    <LanguageContext.Provider value={language}>
      <ProjectProvider>
      <BrowserRouter>
          <Routes>
            <Route element={<AppLayout />}>
              <Route element={<NeedsCurrentService />}>
                <Route index element={<ErrorBoundary><DashboardPage /></ErrorBoundary>} />
                <Route path="projects" element={<ErrorBoundary><ProjectsPage /></ErrorBoundary>} />
                <Route path="projects/:projectId" element={<ErrorBoundary><ProjectDetailPage /></ErrorBoundary>} />
                <Route path="meetings" element={<ErrorBoundary><MeetingsPage /></ErrorBoundary>} />
                <Route path="analytics" element={<ErrorBoundary><AnalyticsPage /></ErrorBoundary>} />
                <Route path="agent-live" element={<ErrorBoundary><AgentLivePage /></ErrorBoundary>} />
                <Route path="failures" element={<ErrorBoundary><FailuresPage /></ErrorBoundary>} />
                <Route path="ecosystem/research" element={<ErrorBoundary><EcosystemResearchPage /></ErrorBoundary>} />
              </Route>
              <Route path="sessions/:sessionId" element={<ErrorBoundary><SessionLanesPage /></ErrorBoundary>} />
              <Route path="tasks" element={<ErrorBoundary><TasksPage /></ErrorBoundary>} />
              <Route path="events" element={<ErrorBoundary><EventsPage /></ErrorBoundary>} />
              <Route path="meetings/:meetingId" element={<ErrorBoundary><MeetingDetailPage /></ErrorBoundary>} />
              <Route path="agents" element={<ErrorBoundary><AgentsPage /></ErrorBoundary>} />
              <Route path="briefings" element={<ErrorBoundary><BriefingsPage /></ErrorBoundary>} />
              <Route path="reports" element={<ErrorBoundary><ReportsPage /></ErrorBoundary>} />
              {/* pipeline 已整域退役（2026-07）：页面已删，仅留重定向让旧书签不断链 */}
              <Route path="pipelines" element={<Navigate to="/workflows" replace />} />
              <Route path="workflows" element={<ErrorBoundary><WorkflowsPage /></ErrorBoundary>} />
              <Route path="workflows/:wfId" element={<ErrorBoundary><WorkflowDetailPage /></ErrorBoundary>} />
              <Route path="prompts" element={<ErrorBoundary><PromptsPage /></ErrorBoundary>} />
              <Route path="ecosystem" element={<ErrorBoundary><EcosystemListPage /></ErrorBoundary>} />
              <Route path="ecosystem/batches" element={<ErrorBoundary><EcosystemBatchesPage /></ErrorBoundary>} />
              <Route path="ecosystem/batches/:batchId" element={<ErrorBoundary><EcosystemBatchDetailPage /></ErrorBoundary>} />
              <Route path="ecosystem/:repoId" element={<ErrorBoundary><EcosystemDetailPage /></ErrorBoundary>} />
              {/* 用量归因页已撤（2026-12-16），由用量概览取代；旧书签跳过去 */}
              <Route path="usage" element={<Navigate to="/usage/overview" replace />} />
              <Route path="usage/overview" element={<ErrorBoundary><UsageOverviewPage /></ErrorBoundary>} />
              <Route path="usage/accounts" element={<ErrorBoundary><AccountUsagePage /></ErrorBoundary>} />
              <Route path="assets" element={<ErrorBoundary><WorkflowAssetsPage /></ErrorBoundary>} />
              <Route path="settings" element={<ErrorBoundary><SettingsPage /></ErrorBoundary>} />
              <Route path="*" element={<NotFoundPage />} />
            </Route>
          </Routes>
        </BrowserRouter>
      </ProjectProvider>
    </LanguageContext.Provider>
  );
}

export default function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <AppWithLanguage />
    </QueryClientProvider>
  );
}
