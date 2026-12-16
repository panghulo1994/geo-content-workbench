export type GeoPage<T> = {
  items: T[];
  total: number;
  next_cursor: string | null;
  has_more: boolean;
  snapshot_max_id: number;
  status_counts?: Record<string, number>;
  overall_status_counts?: Record<string, number>;
};

export function geoSummaryUrl(path: string, filters: Record<string, string | undefined>, cursor?: string) {
  const query = new URLSearchParams({ view: 'summary', limit: '25' });
  for (const [key, value] of Object.entries(filters)) if (value) query.set(key, value);
  if (cursor) query.set('cursor', cursor);
  return `${path}?${query}`;
}

export function validateGeoPage<T>(value: unknown): GeoPage<T> {
  const page = value as GeoPage<T> | null;
  if (!page || Array.isArray(page) || !Array.isArray(page.items)
    || !Number.isSafeInteger(page.total) || page.total < 0
    || !Number.isSafeInteger(page.snapshot_max_id) || page.snapshot_max_id < 0
    || typeof page.has_more !== 'boolean'
    || (page.next_cursor !== null && typeof page.next_cursor !== 'string')
    || (page.has_more !== Boolean(page.next_cursor))) {
    throw new Error('GEO 分页响应无效，请刷新或联系维护人员。');
  }
  return page;
}

export function mergeGeoPages<T extends { id: number }>(head: GeoPage<T>, pages: GeoPage<T>[]): T[] {
  const seen = new Set<number>();
  return [head, ...pages.filter((page) => page.snapshot_max_id === head.snapshot_max_id)]
    .flatMap((page) => page.items).filter((item) => {
      if (seen.has(item.id)) return false;
      seen.add(item.id);
      return true;
    });
}
