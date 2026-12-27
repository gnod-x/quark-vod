import { render } from 'preact';
import { lazy, Suspense } from 'preact/compat';
import { useEffect } from 'preact/hooks';
import { Shell } from './components/Shell';
import { ToastRegion } from './components/ToastRegion';
import { ConfirmDialog } from './components/ConfirmDialog';
import { BASE } from './core/base';
import { authenticated, connectCookieSession, connecting, health, session, sessionEpoch, watchSystemTheme } from './state/session';
import { dirtyRegistry } from './state/dirty';
import { route, startRouter, stopRouter } from './state/router';
import './styles/00-tokens.css';
import './styles/01-base.css';
import './styles/02-shell.css';
import './styles/03-components.css';
import './styles/04-pages.css';
import './styles/05-responsive.css';
import './styles/cinema-media.css';
import './styles/06-interactions.css';
import './styles/07-plan-a.css';
import './styles/transfers.css';
import './styles/following.css';

const CinemaPage = lazy(() => import('./pages/cinema/CinemaPage'));
const AdminDashboardPage = lazy(() => import('./pages/storage/AdminDashboardPage'));
const StagingPage = lazy(() => import('./pages/cinema/StagingPage'));
const EnhancePage = lazy(() => import('./pages/enhance/EnhancePage'));
const AutomationPage = lazy(() => import('./pages/tasks/AutomationPage'));
const TransfersPage = lazy(() => import('./pages/tasks/TransfersPage'));
const OverviewPage = lazy(() => import('./pages/storage/OverviewPage'));
const LifecyclePage = lazy(() => import('./pages/storage/LifecyclePage'));
const ConfigurationPage = lazy(() => import('./pages/settings/ConfigurationPage'));
const SourcesPage = lazy(() => import('./pages/settings/SourcesPage'));
const NotificationsPage = lazy(() => import('./pages/settings/NotificationsPage'));
const ToolsPage = lazy(() => import('./pages/settings/ToolsPage'));
const pages = {
  cinema: CinemaPage, admin: AdminDashboardPage, staging: StagingPage, enhance: EnhancePage,
  automation: AutomationPage, transfers: TransfersPage, overview: OverviewPage, lifecycle: LifecyclePage,
  configuration: ConfigurationPage, sources: SourcesPage, notifications: NotificationsPage, tools: ToolsPage,
};
function App() {
  const current = route.value;
  const Page = pages[current.tab as keyof typeof pages] ?? CinemaPage;
  useEffect(() => {
    const releaseTheme = watchSystemTheme();
    void startRouter();
    const beforeunload = (event: BeforeUnloadEvent) => {
      if (!session.active || !dirtyRegistry.isDirty()) return;
      event.preventDefault(); event.returnValue = '';
    };
    window.addEventListener('beforeunload', beforeunload);
    return () => { releaseTheme(); stopRouter(); window.removeEventListener('beforeunload', beforeunload); };
  }, []);
  return <><Shell>{authenticated.value && <Suspense fallback={<p className="loading-state" role="status">正在读取工作区…</p>}>
    <Page key={sessionEpoch.value + ':' + current.tab} runId={current.runId} />
  </Suspense>}</Shell><ToastRegion /><ConfirmDialog /></>;
}
const mount = document.getElementById('app');
if (!mount) throw new Error('工作台挂载节点缺失。');
render(<App />, mount);
const docs = document.getElementById('docsLink');
if (docs instanceof HTMLAnchorElement) docs.href = BASE + '/docs';
const startupEpoch = session.epoch;
fetch(BASE + '/health', { cache: 'no-store', credentials: 'same-origin' })
  .then(async (response) => {
    if (!response.ok) throw new Error('health');
    return await response.json() as { version?: string; needs_setup?: boolean };
  }).then(async (data) => {
    const version = typeof data.version === 'string' ? data.version : '';
    health.value = {
      status: '服务在线' + (version ? ' · ' + version : ''),
      version,
      needsSetup: Boolean(data.needs_setup),
    };
    const footer = document.getElementById('footerVersion');
    if (footer) footer.textContent = 'Quark VOD' + (version ? ' ' + version : '');
    if (!data.needs_setup && session.isCurrent(startupEpoch) && !connecting.value) {
      try {
        const response = await fetch(BASE + '/api/session/status', {
          cache: 'no-store', credentials: 'same-origin',
        });
        const sessionStatus = await response.json() as { authenticated?: boolean };
        if (response.ok && sessionStatus.authenticated && session.isCurrent(startupEpoch) && !connecting.value) {
          connectCookieSession();
          authenticated.value = true;
        }
      } catch {
        // Keep the login screen available when session restoration fails.
      }
    }
  }).catch(() => { health.value = { status: '服务未连接', version: '', needsSetup: false }; });
