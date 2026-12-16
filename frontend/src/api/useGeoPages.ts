import { useEffect, useRef, useState } from 'react';
import useSWR from 'swr';
import { fetcher } from './fetcher';
import { geoSummaryUrl, mergeGeoPages, validateGeoPage, type GeoPage } from '../utils/geoListPages';

/** Only the head page polls. Older pages are fetched by an explicit user action. */
export function useGeoPages<T extends { id: number }>(
  path: string | null,
  filters: Record<string, string | undefined> = {},
  refreshInterval = 0,
) {
  const key = path ? geoSummaryUrl(path, filters) : null;
  const [tail, setTail] = useState<{ key: string | null; generation: number; pages: GeoPage<T>[] }>({ key, generation: 0, pages: [] });
  const [loadingMore, setLoadingMore] = useState(false);
  const [pageError, setPageError] = useState<unknown>();
  const first = useSWR<GeoPage<T>>(key,
    async (url: string) => validateGeoPage<T>(await fetcher(url)),
    { refreshInterval: tail.key === key && tail.pages.length > 0 ? 0 : refreshInterval,
      refreshWhenHidden: false, revalidateOnFocus: false, shouldRetryOnError: false });
  const generation = useRef({ key, head: first.data, value: 0 });
  const inFlight = useRef<number | null>(null);
  if (generation.current.key !== key || generation.current.head !== first.data) {
    generation.current = { key, head: first.data, value: generation.current.value + 1 };
  }
  const version = generation.current.value;
  useEffect(() => {
    setTail({ key, generation: version, pages: [] });
    setPageError(undefined);
    setLoadingMore(false);
  }, [key, first.data]);
  const pages = tail.key === key && tail.generation === version && first.data
    ? tail.pages.filter((page) => page.snapshot_max_id === first.data?.snapshot_max_id) : [];
  const last = pages[pages.length - 1] ?? first.data;
  async function loadMore() {
    if (!path || !key || inFlight.current === version || !last?.next_cursor || !first.data) return;
    const snapshot = first.data.snapshot_max_id;
    inFlight.current = version;
    setLoadingMore(true);
    setPageError(undefined);
    try {
      const page = validateGeoPage<T>(await fetcher(geoSummaryUrl(path, filters, last.next_cursor)));
      if (generation.current.value !== version) return;
      if (page.snapshot_max_id !== snapshot) throw new Error('列表已变化，请刷新后重试。');
      setTail((previous) => ({
        key, generation: version,
        pages: [...(previous.key === key && previous.generation === version ? previous.pages.filter((p) => p.snapshot_max_id === snapshot) : []), page],
      }));
    } catch (error) {
      if (generation.current.value === version) setPageError(error);
    } finally {
      if (generation.current.value === version) {
        inFlight.current = null;
        setLoadingMore(false);
      }
    }
  }
  async function mutate() {
    generation.current.value += 1;
    setTail({ key, generation: generation.current.value, pages: [] });
    setPageError(undefined);
    setLoadingMore(false);
    return first.mutate();
  }
  return {
    ...first,
    data: first.data ? mergeGeoPages(first.data, pages) : undefined,
    error: first.error ?? pageError,
    total: first.data?.total,
    statusCounts: first.data?.overall_status_counts ?? first.data?.status_counts,
    hasMore: Boolean(last?.has_more),
    viewingHistory: pages.length > 0 && refreshInterval > 0,
    loadingMore, loadMore, mutate,
  };
}
