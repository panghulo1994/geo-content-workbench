import { createContext, useContext, useEffect, useMemo, useRef, useState } from 'react';
import { RefreshCw } from 'lucide-react';
import { useGeoProjects } from '../../api/geo';
import type { GeoProject } from '../../api/types';
import { KNOWLEDGE_PACKS } from '../../utils/profileOptions';

type GeoProjectContextValue = {
  projects: GeoProject[];
  selectedProjectId: number | null;
  selectedProject: GeoProject | null;
  selectedProfileId: string | null;
  setSelectedProfileId: (profileId: string | null) => void;
  setSelectedProjectId: (projectId: number | null) => void;
  refreshProjects: () => Promise<unknown>;
  loading: boolean;
  error: unknown;
};

const GeoProjectContext = createContext<GeoProjectContextValue | null>(null);
const STORAGE_KEY = 'geo-content-workbench.project-id';

export function GeoProjectProvider({ children }: { children: React.ReactNode }) {
  const [selectedProfileId,setSelectedProfileId]=useState<string|null>(()=>{
    const saved=window.localStorage.getItem('enterprise.geo.industry.profile-id');
    return KNOWLEDGE_PACKS.some(p=>p.id===saved)?saved:null;
  });
  const projectsQuery = useGeoProjects();
  const refreshInFlight = useRef<Promise<unknown> | null>(null);
  const [selectedProjectId, setSelectedProjectId] = useState<number | null>(() => {
    try {
      const saved = window.localStorage.getItem(STORAGE_KEY);
      const parsed = saved ? Number(saved) : NaN;
      return Number.isInteger(parsed) && parsed > 0 ? parsed : null;
    } catch {
      return null;
    }
  });
  const projects = projectsQuery.data ?? [];

  useEffect(() => {
    if (projectsQuery.data === undefined || projectsQuery.error) return;
    if (projects.length === 0) {
      setSelectedProjectId(null);
      return;
    }
    if (!selectedProjectId || !projects.some((project) => project.id === selectedProjectId)) {
      setSelectedProjectId(projects[0].id);
    }
  }, [projectsQuery.data, projectsQuery.error, selectedProjectId]);

  useEffect(() => {
    try {
      if (selectedProjectId) window.localStorage.setItem(STORAGE_KEY, String(selectedProjectId));
      else window.localStorage.removeItem(STORAGE_KEY);
    } catch {
      // Storage restrictions must not disable the in-memory project selection.
    }
  }, [selectedProjectId]);
  useEffect(()=>{
    if(selectedProfileId)window.localStorage.setItem('enterprise.geo.industry.profile-id',selectedProfileId);
    else window.localStorage.removeItem('enterprise.geo.industry.profile-id');
  },[selectedProfileId]);

  const refreshProjects = () => {
    if (refreshInFlight.current) return refreshInFlight.current;
    const request = projectsQuery.mutate();
    refreshInFlight.current = request;
    void request.finally(() => { refreshInFlight.current = null; }).catch(() => {});
    return request;
  };

  const value = useMemo<GeoProjectContextValue>(() => ({
    projects,
    selectedProjectId,
    selectedProject: projects.find((project) => project.id === selectedProjectId) ?? null,
    selectedProfileId,
    setSelectedProfileId,
    setSelectedProjectId,
    refreshProjects,
    loading: projectsQuery.isLoading || projectsQuery.isValidating,
    error: projectsQuery.error,
  }), [projects, selectedProjectId, selectedProfileId, projectsQuery]);

  return <GeoProjectContext.Provider value={value}>{children}</GeoProjectContext.Provider>;
}

export function GeoProfileSelector() {
  const {selectedProfileId,setSelectedProfileId}=useGeoProject();
  return <label className="text-xs">当前业务画像<select aria-label="当前业务画像" className="ml-2 rounded-lg border px-3 py-2" value={selectedProfileId || ''} onChange={e=>setSelectedProfileId(e.target.value || null)}>
    <option value="">请明确选择画像</option>{KNOWLEDGE_PACKS.map(p=><option key={p.id} value={p.id}>{p.label}</option>)}
  </select></label>;
}

export function useGeoProject() {
  const context = useContext(GeoProjectContext);
  if (!context) throw new Error('useGeoProject 必须在 GeoProjectProvider 内使用');
  return context;
}

export function GeoProjectSelector() {
  const { projects, selectedProjectId, setSelectedProjectId, refreshProjects, loading, error } = useGeoProject();
  return (
    <div className="flex flex-wrap items-center gap-2 rounded-xl border border-brand-ink/8 bg-brand-surface px-4 py-3 shadow-sm">
      <span className="text-[12px] font-semibold text-brand-secondary">当前 GEO 项目</span>
      <select
        aria-label="当前 GEO 项目"
        value={selectedProjectId ?? ''}
        onChange={(event) => setSelectedProjectId(event.target.value ? Number(event.target.value) : null)}
        className="min-w-[220px] rounded-lg border border-brand-ink/10 bg-brand-surface px-3 py-2 text-[13px] text-brand-primary"
      >
        <option value="">{loading ? '正在加载项目…' : '请选择项目'}</option>
        {selectedProjectId !== null && !projects.some((project) => project.id === selectedProjectId) &&
          <option value={selectedProjectId}>项目 #{selectedProjectId}（{error ? '读取失败' : '正在验证'}）</option>}
        {projects.map((project) => <option key={project.id} value={project.id}>{project.name}</option>)}
      </select>
      <button
        type="button"
        onClick={() => void refreshProjects()}
        disabled={loading}
        className="inline-flex items-center gap-1 rounded-lg border border-brand-ink/10 px-3 py-2 text-[12px] text-brand-secondary"
      >
        <RefreshCw size={13} className={loading ? 'animate-spin' : ''} />
        刷新项目
      </button>
      {Boolean(error) && <span className="text-[12px] text-rose-600">项目加载失败，请确认 GEO 网关可用</span>}
      {!loading && !error && projects.length === 0 && <span className="text-[12px] text-brand-faint">暂无项目，请先创建模板和项目</span>}
    </div>
  );
}
