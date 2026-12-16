import { lazy, Suspense, useEffect, useState, type ReactNode } from 'react';
import { ViewContext } from './ViewContext';
import { GeoProjectProvider } from '../geo/GeoProjectContext';
import Topbar from './Topbar';
import { workspaceViewUrl } from '../../utils/workspaceNavigation';

const HistoryView = lazy(() => import('../history/HistoryView'));
const KnowledgeView = lazy(() => import('../knowledge/KnowledgeView'));
const GeoView = lazy(() => import('../geo/CommunityGeoView'));

const views = { tasks: '任务', knowledge: '知识库', history: '历史', geo_sync: 'GEO 观测' };
type View = keyof typeof views;

function isView(value: string | null): value is View {
  return value !== null && Object.hasOwn(views, value);
}

function readView(): View {
  const view = new URLSearchParams(window.location.search).get('view');
  return isView(view) ? view : 'tasks';
}

export default function CommunityLayout({ children }: { children: ReactNode }) {
  const [view, setView] = useState(readView);
  const [mobileOpen, setMobileOpen] = useState(false);
  useEffect(() => {
    const sync = () => setView(readView());
    window.addEventListener('popstate', sync);
    return () => window.removeEventListener('popstate', sync);
  }, []);
  function navigate(next: string) {
    if (!isView(next)) return;
    if (next !== view) window.history.pushState(null, '', workspaceViewUrl(window.location.href, next));
    setView(next);
    setMobileOpen(false);
  }
  return (
    <ViewContext.Provider value={navigate}>
      <GeoProjectProvider>
        <div className="flex h-screen flex-col overflow-hidden bg-brand-canvas text-brand-primary">
          <Topbar onOpenMenu={() => setMobileOpen(!mobileOpen)} />
          <nav aria-label="社区工作台" className={`${mobileOpen ? 'flex' : 'hidden'} flex-wrap gap-2 border-b border-brand-line px-4 py-2 lg:flex`}>
            {(Object.keys(views) as View[]).map((item) => (
              <button key={item} type="button" aria-current={view === item ? 'page' : undefined}
                className={`rounded-lg px-3 py-2 text-sm ${view === item ? 'bg-brand-tealSubtle text-brand-teal font-semibold' : 'text-brand-secondary'}`}
                onClick={() => navigate(item)}>{views[item]}</button>
            ))}
          </nav>
          <div className="relative min-h-0 flex-1 overflow-hidden">
            <Suspense fallback={<p role="status" className="p-6">正在加载…</p>}>
              {view === 'tasks' && children}
              {view === 'knowledge' && <KnowledgeView />}
              {view === 'history' && <HistoryView setView={navigate} />}
              {view === 'geo_sync' && <GeoView />}
            </Suspense>
          </div>
        </div>
      </GeoProjectProvider>
    </ViewContext.Provider>
  );
}
