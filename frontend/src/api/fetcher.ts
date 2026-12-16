import useSWR from 'swr';
import { requestJson } from './request';
export { DEFAULT_TIMEOUT_MS, TIMEOUT_OVERRIDES, resolveTimeoutMs, isRequestTimeoutError } from './request';
import { normalizeKbDocs } from './kbDocs';
import type {
  AgentsView,
  AssistantStatusView,
  ExecutionGroupsResponse,
  MintPairingCodeRequest,
  MintPairingCodeResponse,
  RevokeRoleResponse,
  TaskView,
  TopicCandidateEvidenceResponse,
  WorkflowView,
  MigrationIsolation,
} from './types';
import { IS_COMMUNITY_BUILD } from '../buildVariant';
import { resolveRunState } from '../utils/runState';

export const fetcher = requestJson;

export { initSession } from './session';

export type PlatformFillRetryResult = {
  platform: string;
  filled: boolean;
  message: string;
  run?: unknown;
  view?: TaskView;
};

export const confirmPlatformCoverMissing = (
  taskId: string,
  platform: string,
  evidence: string,
) => fetcher(
  `/api/tasks/${encodeURIComponent(taskId)}/platform-fill/confirm-cover-missing`,
  {
    method: 'POST',
    body: JSON.stringify({ platform, evidence }),
  },
);

export const confirmPlatformBodyMissing = (
  taskId: string,
  platform: string,
  evidence: string,
) => fetcher(
  `/api/tasks/${encodeURIComponent(taskId)}/platform-fill/confirm-body-missing`,
  {
    method: 'POST',
    body: JSON.stringify({ platform, evidence }),
  },
);

export const retryPlatformFill = (
  taskId: string,
  platform: string,
) => fetcher(
  `/api/tasks/${encodeURIComponent(taskId)}/platform-fill/retry`,
  {
    method: 'POST',
    body: JSON.stringify({ platform }),
  },
) as Promise<PlatformFillRetryResult>;

export function useTasks() {
  const { data, error, isLoading, mutate } = useSWR<TaskView>('/api/tasks/current', fetcher, {
    refreshInterval: (view) => {
      if (!view?.task) return 0;
      const runKind = resolveRunState(view).kind;
      if (runKind === 'running' || runKind === 'lease_expired' || runKind === 'stalled' || runKind === 'attention') {
        return 2500;
      }
      const status = view.task.status;
      if (status === 'running' || status === 'ready' || status === 'created') {
        return 2500;
      }
      if (!IS_COMMUNITY_BUILD &&
        (status === 'blocked' || status === 'needs_revision') &&
        (view.task.current_stage === 'safe_fill' || view.task.current_stage === 'fill_verify')
      ) {
        return 4000;
      }
      return 0;
    }
  });
  return { data, error, isLoading, mutate };
}

export function useTopicCandidateEvidence(taskId?: string | null) {
  return useSWR<TopicCandidateEvidenceResponse>(
    taskId
      ? `/api/tasks/${encodeURIComponent(taskId)}/topic-candidate-evidence`
      : null,
    fetcher,
    {
      shouldRetryOnError: false,
      revalidateOnFocus: true,
    },
  );
}

export function useWorkflow() {
  return useSWR<WorkflowView>('/api/workflow', fetcher);
}

export function useAgents() {
  return useSWR<AgentsView>('/api/agents', fetcher);
}

export function useAssistantStatus(executionGroup?: string | null) {
  const query = executionGroup ? `?execution_group=${encodeURIComponent(executionGroup)}` : '';
  return useSWR<AssistantStatusView>(`/api/studio/assistant/status${query}`, fetcher, {
    refreshInterval: 3000,
    shouldRetryOnError: true,
    errorRetryInterval: 3000,
  });
}

export function useExecutionGroups(enabled = true) {
  return useSWR<ExecutionGroupsResponse>(enabled ? '/api/studio/execution-groups' : null, fetcher, {
    refreshInterval: 5000,
    shouldRetryOnError: true,
    errorRetryInterval: 5000,
  });
}

export const mintPairingCode = (
  payload: MintPairingCodeRequest,
) => fetcher('/api/studio/execution-groups/pairing-codes', {
  method: 'POST',
  body: JSON.stringify(payload),
}) as Promise<MintPairingCodeResponse>;

export const revokeGroupRole = (
  group: string,
  role: string,
) => fetcher(`/api/studio/execution-groups/${encodeURIComponent(group)}/revoke`, {
  method: 'POST',
  body: JSON.stringify({ role }),
}) as Promise<RevokeRoleResponse>;

export type HistoryItem = {
  task_id: string;
  title?: string;
  status?: string;
  current_stage?: string;
  execution_epoch?: number;
  updated_at?: string;
  migration_isolation?: MigrationIsolation;
};

export function useHistory() {
  return useSWR<{ items: HistoryItem[] }>('/api/tasks/history', fetcher);
}

export function useGeoTasks() {
  return useSWR<{ items: HistoryItem[] }>('/api/tasks?source=geo', fetcher, {
    refreshInterval: 5000,
  });
}

export function useGeoHistory() {
  return useSWR<{ items: HistoryItem[] }>('/api/tasks/history?source=geo', fetcher);
}

// ── 卡住的出站派发（in_doubt）───────────────────────────
//
// 2026-09-17 审计：云端队列攒了 9 条 in_doubt（最早 09-10）。这个状态的含义是
// "动作可能已经真的执行过，但结果未知"，所以 outbound_worker 明确永不重派，
// `deploy/cloud/FREEZE_RECEIPT.md:56` 又把它列为数据冻结的阻断项 —— 在补上这个
// 面之前，它既看不见也处置不掉，只能进容器读 dispatch.db。
export type StuckDispatch = {
  dispatch_id: string;
  action: string;
  status: string;
  target_client_id?: string | null;
  created_at?: number;
  deadline?: number;
  error_code?: string;
  error_message?: string;
  task_id?: string;
  platform?: string;
};

export function useStuckDispatches() {
  return useSWR<{ items: StuckDispatch[]; count: number }>(
    '/api/outbound/dispatches?status=in_doubt',
    fetcher,
    { shouldRetryOnError: false },
  );
}

export const resolveStuckDispatch = (
  dispatchId: string,
  actor: string,
  reason: string,
) => fetcher(
  `/api/outbound/dispatches/${encodeURIComponent(dispatchId)}/resolve-in-doubt`,
  {
    method: 'POST',
    body: JSON.stringify({ actor, reason }),
  },
) as Promise<StuckDispatch>;

// ── 知识库 API hooks ──────────────────────────────────────

export type KbHealthData = { ok: boolean; status_machine?: string };
export type KbFileMetadata = {
  title?: string;
  industry?: string;
  doc_type?: string;
  source_level?: string;
  risk_level?: string;
  recommended_filename?: string;
  recommended_dir?: string;
  quality_score?: number;
  decision?: string;
  summary?: string;
  keywords?: string[];
  suggested_questions?: string[];
};

export type KbFile = {
  file_id: string;
  filename: string;
  status: string; // uploaded | analyzing | analyzed | processing | processed | reviewed | needs_review | ingested | *_failed
  size?: number;
  uploaded_at?: string;
  file_type?: string;
  industry?: string;
  error_msg?: string;
  metadata?: KbFileMetadata;
};

export type KbDoc = {
  profile_id?: string;
  updated?: string;
  index_status?: string;
  title: string;
  path: string;
  source_path?: string;
  size?: number;
  updated_at?: string;
  industry?: string;
  doc_type?: string;
  risk_level?: string;
  source_level?: string;
  tags?: string[];
  excerpt?: string;
};

export type KbDashboard = {
  total_files?: number;
  total_docs?: number;
  pending_files?: number;
  confirmed_files?: number;
  index_status?: string;
  next_step_suggestion?: {
    action: string;
    label: string;
    description: string;
  };
  recent_ingested?: Array<{
    title: string;
    path: string;
    ingested_at: string;
    industry?: string;
  }>;
};

export type KbPreviewData = {
  file_id: string;
  filename: string;
  status: string;
  raw_content?: string;
  processed_content?: string;
  metadata?: KbFileMetadata;
  editable?: boolean;
};

export type KbLlmConfig = {
  base_url?: string;
  model?: string;
  api_key?: string;
  masked_key?: string;
  is_connected?: boolean;
};

export type KbRetrieveResult = {
  query: string;
  count: number;
  results: Array<{
    title: string;
    source_path: string;
    content_snippet: string;
    relevance_score: number;
    method?: string;
  }>;
};

export function useKbHealth() {
  return useSWR<KbHealthData>('/api/kb/health', fetcher, {
    refreshInterval: 30000,
    shouldRetryOnError: false,
  });
}

export function useKbFiles() {
  const { data, ...rest } = useSWR<any>('/api/kb/files', fetcher);
  const files: KbFile[] = Array.isArray(data) ? data : Array.isArray(data?.files) ? data.files.map((f: any) => ({
    file_id: f.file_id || f.id,
    filename: f.filename,
    status: f.status,
    size: f.size,
    uploaded_at: f.uploaded_at,
    file_type: f.file_type,
    industry: f.industry,
    error_msg: f.error_msg,
    metadata: f.metadata,
  })) : [];
  return { data: files, ...rest };
}

export function useKbDocs() {
  return useSWR<KbDoc[]>('/api/kb/docs', async (url: string) =>
    normalizeKbDocs<KbDoc>(await fetcher(url)));
}

export function useKbDashboard() {
  return useSWR<KbDashboard>('/api/kb/dashboard', fetcher);
}

export function useKbLlmConfig() {
  return useSWR<KbLlmConfig>('/api/kb/llm/config', fetcher);
}

export function useKbExtensions() {
  return useSWR<{ extensions: string[] }>('/api/kb/extensions', fetcher);
}

// ── 数据系统 API hooks ────────────────────────────────────

export type DataAgentAction = {
  action: string;
  desc: string;
  method: string;
};

export type DataAgent = {
  name: string;
  display_name: string;
  ok: boolean;
  version: string;
  actions: DataAgentAction[];
};

export type DataRecord = {
  id?: string;
  title?: string;
  platform: string;
  publish_time?: string;
  reads?: number | null;
  likes?: number | null;
  comments?: number | null;
  shares?: number | null;
  collects?: number | null;
  url?: string;
  meta?: {
    title?: string;
    topic?: string;
    content_type?: string;
  };
};

export type DataStatus = {
  total_content?: number;
  total_days?: number;
  today_count?: number;
  today_reads?: number | null;
  today_records?: Record<string, DataRecord[]>;
  recent_reports?: Array<{ date: string; name: string; path: string }>;
};

export type DataVisuals = {
  contract_version: 'analytics.visuals.v1';
  generated_at: string | null;
  period: {
    days: number;
    start_date: string | null;
    end_date: string | null;
    timezone: 'Asia/Shanghai';
  };
  aggregation_semantics: {
    content_inclusion: 'snapshot_date_or_publish_date_fallback_in_period';
    metric_basis: 'latest_snapshot_cumulative';
    bucket_basis: 'snapshot_date_or_publish_date_fallback';
    empty_bucket: 'no_observation';
    source_missing_metric_policy: 'upstream_normalizes_missing_or_invalid_to_zero';
    date_fallback: 'publish_time_or_publish_date_when_snapshot_time_missing';
  };
  coverage: {
    status: 'ready' | 'partial' | 'empty';
    sample_count: number | null;
    active_platforms: number | null;
    last_observed_at: string | null;
    freshness_status: 'observed' | 'no_observation' | string;
    stale: boolean | null;
    stale_reason: string | null;
    missing_fields: string[];
  };
  summary: {
    total_reads: number | null;
    total_interactions: number | null;
    total_content: number | null;
    active_platforms: number | null;
    avg_reads: number | null;
    interaction_rate: number | null;
    top_platform: string | null;
  };
  platforms: Array<{
    platform: string | null;
    platform_name: string | null;
    content_count: number | null;
    reads: number | null;
    likes: number | null;
    comments: number | null;
    shares: number | null;
    collects: number | null;
    interactions: number | null;
    read_share: number | null;
    bar_pct: number | null;
    interaction_rate: number | null;
  }>;
  trend_buckets: Array<{
    date: string | null;
    reads: number | null;
    interactions: number | null;
    content_count: number | null;
    bar_pct: number | null;
    has_observation: boolean;
  }>;
  interaction_mix: Array<{
    name: string | null;
    key: string | null;
    value: number | null;
    bar_pct: number | null;
  }>;
  top_by_reads: DataVisualContentSnapshot[];
  top_by_interactions: DataVisualContentSnapshot[];
  latest: DataVisualContentSnapshot[];
};

export type DataVisualContentSnapshot = {
    content_id: string | null;
    title: string | null;
    platform: string | null;
    platform_name: string | null;
    date: string | null;
    recorded_at: string | null;
    reads: number | null;
    likes: number | null;
    comments: number | null;
    shares: number | null;
    collects: number | null;
    interactions: number | null;
    read_delta: number | null;
    interaction_rate: number | null;
};

export type CommentDetail = {
  comment_id?: string;
  user_name?: string;
  author?: string;
  user_avatar?: string;
  content?: string;
  created_at?: string;
  sort_ts?: number;
  likes?: number;
  replied?: boolean;
  reply_text?: string;
};

export type DataCommentItem = {
  title: string;
  platform: string;
  platform_name?: string;
  platform_icon?: string;
  content_id?: string;
  work_id?: string;
  content_type?: string;
  comments_count?: number;
  comment_count?: number;
  reads?: number;
  likes?: number;
  reply_url?: string;
  reply_link?: string;
  post_url?: string;
  work_link?: string;
  publish_time?: string;
  status?: '待处理' | '已回复' | string;
  comments?: CommentDetail[];
  reply_candidates?: Array<{
    comment_id?: string;
    suggestion?: string;
    confidence?: number;
  }>;
};
export type DataOperationExpert = {
  base: {
    total_works: number;
    rules_loaded: boolean;
    hot_topics_count: number;
    hot_sources: string[];
  };
  judgment: {
    priority_platform: string;
    analyzable_works: number;
    external_hot: string;
  };
  priority_actions: Array<{
    platform: string;
    action: string;
    reason: string;
  }>;
  hot_tags: string[];
};

export type DataMonitorStatus = {
  enabled: boolean;
  running: boolean;
  interval_seconds: number;
  last_run_at: string;
  next_run_at: string;
  last_error: string;
  last_output: string;
  error?: string;
  events: Array<{
    time: string;
    kind: 'content' | 'account';
    platform: string;
    platform_name: string;
    title: string;
    metric: string;
    metric_name: string;
    delta: number;
    value: number;
  }>;
  current: Array<{
    platform_name: string;
    title: string;
    reads: number | null;
    likes: number | null;
    comments: number | null;
    shares: number | null;
    collects: number | null;
    recorded_at: string;
  }>;
};

export type DataAnalysis = {
  platform_stats: Array<{
    platform: string;
    count: number;
    total_reads: number;
    avg_reads: number;
    ctr: string;
    engagement_rate: string;
  }>;
  top_content: Array<{
    title: string;
    platform: string;
    reads: number;
    engagement: number;
  }>;
  weekly_trend: Array<{
    platform: string;
    change_pct: number;
    direction: string;
  }>;
  suggestions: string[];
  alerts: string[];
};

export type DataReportItem = {
  name: string;
  path: string;
  date: string;
  type: string;
};

export type TrendingTopic = {
  topic: string;
  platform: string;
  content_type: string;
  reads: number | null;
  likes: number | null;
  comments: number | null;
  shares: number | null;
  publish_date: string;
  trend_score: number | null;
  ranking_metric: 'reads' | 'exposure' | null;
  ranking_value: number | null;
};

export type TrendingTopicsData = {
  profile_id: string;
  days: number;
  tax_only: boolean;
  results: TrendingTopic[];
  count: number;
};

export function useDataStatus() {
  return useSWR<DataStatus>('/api/data/status', fetcher, {
    refreshInterval: 30000,
    shouldRetryOnError: false,
  });
}

export function useDataAgents() {
  return useSWR<{ agents: DataAgent[] } | DataAgent[]>('/api/data/agents', fetcher);
}

export function useDataVisuals(days = 7) {
  return useSWR<DataVisuals>(`/api/data/visuals?days=${days}`, fetcher);
}

export function useDataComments(platform = 'all') {
  return useSWR<{ comments: DataCommentItem[] } | DataCommentItem[]>(
    `/api/data/comments${platform !== 'all' ? `?platform=${platform}` : ''}`,
    fetcher,
  );
}

export function useOperationExpert() {
  return useSWR<DataOperationExpert>('/api/data/operation-expert', fetcher);
}

export function useDataMonitorStatus() {
  return useSWR<DataMonitorStatus>('/api/data/monitor/status', fetcher, {
    refreshInterval: 10000,
    shouldRetryOnError: false,
  });
}

export function useDataAnalysis() {
  return useSWR<DataAnalysis>('/api/data/analysis', fetcher);
}

export function useDataReports() {
  return useSWR<{ reports: DataReportItem[] } | DataReportItem[]>('/api/data/reports', fetcher);
}

export function useTrendingTopics(days = 7, limit = 10, profileId = 'general', enabled = true) {
  const response = useSWR<TrendingTopicsData>(
    enabled && !IS_COMMUNITY_BUILD ? `/api/data/trending-topics?days=${days}&limit=${limit}&tax_only=true&profile_id=${encodeURIComponent(profileId)}` : null,
    fetcher,
    { keepPreviousData: false },
  );
  return { ...response, data: response.data?.profile_id === profileId ? response.data : undefined };
}

export type HotTopic = {
  title: string;
  hot_value: number;
  category: string;
  label: string;
  source: string;
};

export type HotTopicsData = {
  profile_id: string;
  results: HotTopic[];
  count: number;
  fetched_at: string;
  stale?: boolean;
  unavailable_reason?: string;
};

export function useHotTopics(limit = 10, profileId = 'general') {
  const response = useSWR<HotTopicsData>(
    IS_COMMUNITY_BUILD ? null : `/api/data/hot-topics?limit=${limit}&profile_id=${encodeURIComponent(profileId)}`,
    fetcher,
    { keepPreviousData: false },
  );
  return { ...response, data: response.data?.profile_id === profileId ? response.data : undefined };
}


export type SystemMetrics = {
  contract_version: string;
  data_system: {
    status: string;
    total_reads: number;
    total_interactions: number;
    total_content: number;
    active_platforms: number;
    total_tasks: number;
    completed_tasks: number;
    total_artifacts: number;
  };
  geo_system: {
    status: string;
    projects_count: number;
    keywords_tracked: number;
    ai_models_monitored: number;
    brand_recommendation_rate: number;
    baselines_count: number;
  };
};

export function useSystemMetrics() {
  return useSWR<SystemMetrics>('/api/dashboard/system-metrics', fetcher, {
    refreshInterval: 15000,
    revalidateOnFocus: true,
  });
}
