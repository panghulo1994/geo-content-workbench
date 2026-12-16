import { canAdoptGeoSemantic, selectGeoTopicSuggestions, type GeoTopicSuggestion } from './geoFeedback';

// Summaries are only list entries. They must never be used as task feedback.
export type GeoTopicSummary = { id: number; diagnosticId: number; title: string };
type State = {
  items: GeoTopicSummary[];
  nextBeforeId: number | null;
  loading: boolean;
  error: string | null;
  pendingId: number | null;
  detailError: string | null;
};
type Page = { items: unknown[]; next_before_id: number | null };
const errorMessage = (error: unknown) => error instanceof Error ? error.message : String(error);
const object = (value: unknown): Record<string, unknown> => value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {};

function readSummary(value: unknown, projectId: number): GeoTopicSummary | null {
  const record = object(value);
  const meta = object(record.metadata);
  const title = object(meta.optimization_strategy).suggested_title;
  if (record.project_id !== projectId || record.kind !== 'attribution' || record.status !== 'ready' ||
      record.execution_mode !== 'real' || meta.analysis_mode !== 'real_llm' || !canAdoptGeoSemantic(meta) ||
      !Number.isInteger(record.id) || Number(record.id) <= 0 ||
      !Number.isInteger(meta.diagnostic_record_id) || Number(meta.diagnostic_record_id) <= 0 ||
      typeof title !== 'string' || !title.trim()) return null;
  return { id: Number(record.id), diagnosticId: Number(meta.diagnostic_record_id), title: title.trim() };
}

export function createGeoTopicSuggestions(projectId: number | null, fetcher: (url: string) => Promise<unknown>) {
  let state: State = { items: [], nextBeforeId: null, loading: Boolean(projectId), error: null, pendingId: null, detailError: null };
  let listRequest = 0;
  let detailRequest = 0;
  let disposed = false;
  const listeners = new Set<() => void>();
  const update = (patch: Partial<State>) => {
    state = { ...state, ...patch };
    listeners.forEach(listener => listener());
  };
  const cancel = () => { detailRequest++; update({ pendingId: null, detailError: null }); };
  async function load(beforeId: number | null) {
    if (!projectId || disposed) return;
    const request = ++listRequest;
    update({ loading: true, error: null });
    try {
      const page = await fetcher(`/api/geo/projects/${projectId}/records?view=topic_suggestions&limit=5${beforeId ? `&before_id=${beforeId}` : ''}`) as Page;
      if (disposed || request !== listRequest) return;
      if (!page || !Array.isArray(page.items) || !(page.next_before_id === null || (Number.isInteger(page.next_before_id) && page.next_before_id > 0 && (!beforeId || page.next_before_id < beforeId)))) {
        throw new Error('GEO 建议分页响应无效，请刷新重试');
      }
      const incoming = page.items.map(item => readSummary(item, projectId)).filter((item): item is GeoTopicSummary => item !== null);
      const ids = new Set<number>();
      const items = [...(beforeId ? state.items : []), ...incoming].filter(item => {
        // The server deduplicates complete titles. Identical truncated previews
        // may belong to different suggestions and must remain selectable.
        if (ids.has(item.id)) return false;
        ids.add(item.id); return true;
      });
      update({ items, nextBeforeId: page.next_before_id, loading: false });
    } catch (error) {
      if (!disposed && request === listRequest) update({ error: errorMessage(error), loading: false });
    }
  }
  return {
    getSnapshot: () => state,
    subscribe: (listener: () => void) => { listeners.add(listener); return () => { listeners.delete(listener); }; },
    refresh: () => { disposed = false; cancel(); update({ items: [], nextBeforeId: null }); return load(null); },
    loadMore: () => state.loading || !state.nextBeforeId ? Promise.resolve() : load(state.nextBeforeId),
    cancel,
    dispose: () => { disposed = true; listRequest++; detailRequest++; },
    async choose(summary: GeoTopicSummary, onSelect: (suggestion: GeoTopicSuggestion) => void) {
      if (disposed || !projectId || !state.items.some(item => item.id === summary.id && item.diagnosticId === summary.diagnosticId)) return;
      const request = ++detailRequest;
      update({ pendingId: summary.id, detailError: null });
      try {
        const detail = await fetcher(`/api/geo/test-runs/${summary.diagnosticId}/attribution?attribution_record_id=${summary.id}`);
        if (disposed || request !== detailRequest) return;
        const suggestion = selectGeoTopicSuggestions([detail], projectId)[0];
        if (!suggestion || suggestion.lineage.attribution_record_id !== summary.id || suggestion.lineage.diagnostic_record_id !== summary.diagnosticId) {
          throw new Error('建议详情已变化或不可采用，请刷新建议后重试');
        }
        update({ pendingId: null });
        onSelect(suggestion);
      } catch (error) {
        if (!disposed && request === detailRequest) update({ pendingId: null, detailError: errorMessage(error) });
      }
    },
  };
}
