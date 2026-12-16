import useSWR from 'swr';
import { fetcher } from './fetcher';
import type {
  GeoSyncEvent,
  GeoTaskBinding,
  GeoTaskSyncState,
} from './types';

const taskGeoSyncPath = (taskId: string) => (
  `/api/tasks/${encodeURIComponent(taskId)}/geo-sync`
);

export function useGeoTaskSync(taskId: string | null) {
  return useSWR<GeoTaskSyncState>(
    taskId ? taskGeoSyncPath(taskId) : null,
    fetcher,
    {
      refreshInterval: 5000,
      shouldRetryOnError: false,
    },
  );
}

export async function bindGeoTask(taskId: string, projectId: number) {
  return fetcher(
    `/api/tasks/${encodeURIComponent(taskId)}/geo-binding`,
    {
      method: 'PUT',
      body: JSON.stringify({ project_id: projectId }),
    },
  ) as Promise<{ binding: GeoTaskBinding; geo_status_code: number }>;
}

export async function enqueueGeoTaskSync(
  taskId: string,
  sourceExecutionMode?: 'real' | 'simulation' | 'test_fixture',
) {
  return fetcher(
    `/api/tasks/${encodeURIComponent(taskId)}/geo-sync/enqueue`,
    {
      method: 'POST',
      body: JSON.stringify(
        sourceExecutionMode
          ? { source_execution_mode: sourceExecutionMode }
          : {},
      ),
    },
  ) as Promise<GeoSyncEvent>;
}

export async function dispatchGeoSyncEvent(messageId: string) {
  return fetcher(
    `/api/geo-sync/${encodeURIComponent(messageId)}/dispatch`,
    { method: 'POST', body: JSON.stringify({}) },
  ) as Promise<GeoSyncEvent>;
}

export async function requeueGeoSyncEvent(messageId: string) {
  return fetcher(
    `/api/geo-sync/${encodeURIComponent(messageId)}/requeue`,
    { method: 'POST', body: JSON.stringify({}) },
  ) as Promise<GeoSyncEvent>;
}
