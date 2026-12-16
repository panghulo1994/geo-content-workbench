import { Lightbulb, RefreshCw } from 'lucide-react';
import { useGeoProjects } from '../../api/geo';
import { useGeoTopicSuggestions } from '../../api/geoTopicSuggestions';
import { useGeoProject } from '../geo/GeoProjectContext';
import { type GeoTopicSuggestion } from '../../utils/geoFeedback';

export default function GeoTopicSuggestions({ selected, onSelect, onPendingChange }: {
  selected: GeoTopicSuggestion | null;
  onSelect: (suggestion: GeoTopicSuggestion | null) => void;
  onPendingChange?: (pending: boolean) => void;
}) {
  const { selectedProjectId, setSelectedProjectId } = useGeoProject();
  const projects = useGeoProjects();
  const records = useGeoTopicSuggestions(selectedProjectId, onPendingChange);
  const suggestions = records.items;
  const error = projects.error || records.error;
  const loading = projects.isLoading || records.loading;
  return (
    <section aria-label="GEO 选题建议" className="mb-5 rounded-2xl border border-amber-500/15 bg-amber-50/30 p-4">
      <div className="mb-2 flex flex-wrap items-center gap-2">
        <Lightbulb size={15} className="text-amber-600" />
        <span className="text-[12px] font-bold text-amber-600">GEO 选题建议</span>
        <span className="text-[10px] text-brand-tertiary">根据复测归因 · 点击采用一个方向</span>
        <button type="button" aria-label="刷新 GEO 选题建议" onClick={() => { onSelect(null); void Promise.allSettled([projects.mutate(), records.refresh()]); }}
          className="ml-auto flex items-center gap-1 text-[11px] text-brand-secondary">
          <RefreshCw size={12} className={records.loading ? 'animate-spin' : ''} />刷新
        </button>
      </div>
      <select aria-label="选题建议所属 GEO 项目" value={selectedProjectId ?? ''}
        onChange={event => { records.cancel(); onSelect(null); setSelectedProjectId(Number(event.target.value) || null); }}
        className="mb-3 max-w-full rounded-lg border border-amber-500/15 bg-white px-2 py-1 text-[12px] text-brand-secondary">
        <option value="">{projects.isLoading ? '正在加载项目…' : '请选择 GEO 项目'}</option>
        {(projects.data ?? []).map(project => <option key={project.id} value={project.id}>{project.name}</option>)}
      </select>
      {error && <p role="alert" className="text-[12px] text-rose-600">GEO 建议读取失败：{error instanceof Error ? error.message : String(error)}。可点击刷新重试，或自行填写选题方向。</p>}
      {loading && suggestions.length === 0 ? <p role="status" className="text-[12px] text-brand-tertiary">正在读取 GEO 选题建议…</p>
        : suggestions.length === 0 && !error ? <p className="text-[12px] text-brand-tertiary">当前项目暂无可用建议。GEO 完成真实复测和归因后会显示在这里；现在也可上传材料或填写选题方向。</p>
        : <div className="flex flex-col gap-2">
          {suggestions.map(suggestion => (
            <button type="button" key={suggestion.id}
              aria-pressed={selected?.lineage.attribution_record_id === suggestion.id && selected?.lineage.project_id === selectedProjectId}
              aria-busy={records.pendingId === suggestion.id}
              onClick={() => { onSelect(null); void records.choose(suggestion, onSelect); }}
              className="cursor-pointer rounded-lg border border-amber-500/20 bg-white px-3 py-2 text-left text-[12px] leading-relaxed text-brand-primary transition hover:border-amber-500/60 aria-pressed:border-amber-600 aria-pressed:bg-amber-50">
              {suggestion.title}
              <span className="mt-1 block text-[10px] text-brand-tertiary">诊断 #{suggestion.diagnosticId} · 归因 #{suggestion.id}</span>
            </button>
          ))}
        </div>}
      {records.nextBeforeId !== null && <button type="button" disabled={records.loading} onClick={() => void records.loadMore()}
        className="mt-2 text-[12px] text-amber-700 underline disabled:opacity-50">{records.loading ? '正在加载更多…' : '加载更多建议'}</button>}
      {records.pendingId !== null && <p role="status" className="mt-2 text-[12px] text-brand-secondary">正在读取完整建议…
        <button type="button" onClick={() => records.cancel()} className="ml-2 text-amber-700 underline">取消读取</button></p>}
      {records.detailError && <p role="alert" className="mt-2 text-[12px] text-rose-600">GEO 建议详情读取失败：{records.detailError}。尚未采用，可重新点击建议重试。</p>}
      {selected && <div className="mt-3 text-[12px] leading-relaxed text-brand-secondary">
        <p>已采用：{selected.title}</p>
        <p className="mt-1 text-[11px] text-brand-tertiary">完整建议与来源关联将带入选题研究；上方补充重点会一并保留。建议仍需事实核查。</p>
        <button type="button" onClick={() => { records.cancel(); onSelect(null); }} className="mt-1 text-amber-700 underline">取消采用</button>
      </div>}
    </section>
  );
}
