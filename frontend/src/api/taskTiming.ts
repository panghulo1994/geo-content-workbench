export interface TimingTotals {
 system_seconds: number | null; human_wait_seconds: number | null;
 overlap_seconds: number | null; uncategorized_seconds: number | null;
 total_seconds: number | null; recorded_execution_seconds: number | null;
 historical_incomplete: boolean;
}
export interface TimingRecord {
 kind: 'system' | 'human_wait' | 'automated_gate' | 'unclassified_gate'; record_id: string; stage_id: string; gate_id?: string;
 execution_epoch: number | null; attempt_number: number | null; segment_number: number | null;
 status: string; started_at: string | null; ended_at: string | null; duration_seconds: number | null;
 ongoing: boolean; evidence_source: string; evidence_gap?: string | boolean | null;
}
export interface TaskTiming {
 task_id: string; as_of: string; totals: TimingTotals;
 epochs: (TimingTotals & {execution_epoch: number; started_at: string | null; ended_at: string | null})[];
 records: TimingRecord[]; historical_incomplete: boolean; evidence_gaps: string[];
}
export const timingPath = (taskId: string, csv = false) => `/api/tasks/${encodeURIComponent(taskId)}/timing${csv ? '.csv' : ''}`;
export function matchingTiming<T extends {task_id: string}>(value: T | undefined, taskId: string): T | undefined {
 return value?.task_id === taskId ? value : undefined;
}
export function timingDuration(seconds: number | null | undefined): string {
 if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return '未知';
 const s = Math.floor(seconds);
 return [s >= 3600 ? `${Math.floor(s/3600)} 小时` : '', s >= 60 ? `${Math.floor(s/60)%60} 分` : '', `${s%60} 秒`].filter(Boolean).join(' ');
}
// Callers resolve the URL through appUrl; same-origin cookies match the JSON fetcher.
export async function fetchTimingCsv(url: string, signal?: AbortSignal, request: typeof fetch = fetch): Promise<Blob> {
 const response = await request(url, {credentials:'same-origin', signal: signal ?? AbortSignal.timeout(60_000), headers:{Accept:'text/csv'}});
 if (!response.ok) throw new Error(`CSV 导出失败（HTTP ${response.status}），请核对登录状态后重试。`);
 if (!response.headers.get('content-type')?.toLowerCase().includes('text/csv')) throw new Error('CSV 导出未返回有效文件，请核对登录状态后重试。');
 return response.blob();
}

export const timingRecordKey = (row: Pick<TimingRecord, "kind" | "record_id" | "segment_number">): string => JSON.stringify([row.kind, row.record_id, row.segment_number]);
