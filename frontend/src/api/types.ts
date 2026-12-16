export type TaskStatus =
  | 'pending'
  | 'created'
  | 'ready'
  | 'running'
  | 'waiting_human'
  | 'waiting_input'
  | 'needs_revision'
  | 'blocked'
  | 'completed'
  | 'cancelled';

export type MigrationIsolation = {
  read_only: boolean;
  manifest_sha256: string;
  reason?: string;
};

export type Task = {
  task_id: string;
  revision: number;
  title: string;
  user_request: string;
  content_type: string;
  target_platforms: string[];
  status: TaskStatus;
  current_stage: string;
  execution_epoch: number;
  workflow_mode?: string;
  execution_group?: string;
  profile_id?: string;
  updated_at?: string;
  migration_isolation?: MigrationIsolation;
};

export type Artifact = {
  artifact_id: string;
  artifact_type: string;
  status?: string;
  content_hash: string;
  producer_agent: string;
  content: unknown;
};

export type TopicCandidateEvidenceResponse = {
  schema_version: 'topic-candidate-evidence.v1';
  task_id: string;
  status: 'ready' | 'not_ready' | string;
  projection_origin: 'persisted_topic_brief' | string;
  artifact: {
    artifact_id: string;
    version: number;
    content_hash: string;
    created_at: string;
  } | null;
  publication_scan: {
    status: string;
    checked_at: string | null;
    record_count: number | null;
    truncated: boolean;
    scope: string;
  } | null;
  groups: Array<{
    candidate_group: string;
    count: number;
    items: Array<{
      candidate_id: string;
      title: string;
      history_reference: {
        status: string;
        sample_count: number | null;
        mean_reads: number | null;
        confidence: string | null;
        source_kind: string | null;
      };
      publication_history_check: {
        status: string;
        message: string | null;
        match_count: number | null;
        matches_truncated: boolean;
        matches: Array<{
          record_id: string;
          title: string;
          platform: string;
        }>;
      };
      source_context: {
        status: string;
        reason_code: string | null;
        message: string | null;
      };
    }>;
  }>;
  candidate_count: number;
  generated_at: string;
};

export type Stage = {
  id: string;
  name: string;
  owner: string;
  kind: string;
  status?: TaskStatus;
};

export type Gate = {
  gate_instance_id: string;
  gate_id: string;
  stage_id: string;
  execution_epoch?: number;
  status?: 'open' | 'resolved' | 'cancelled' | string;
  opened_at?: string;
  required_artifact_ids: string[];
  review?: {
    quick_pass?: { available?: boolean };
  };
};

export type Supervision = {
  status: string;
  next_action?: string;
  action?: string;
  retry_count?: number;
  max_retries?: number;
  report?: {
    stage_id?: string;
    summary?: string;
    retry_count?: number;
    max_retries?: number;
  };
  current?: {
    content?: unknown;
    producer_stage?: string;
  } | null;
};

export type TaskEvent = {
  event_type: string;
  actor: string;
  payload: unknown;
  created_at: string;
};

export type TaskError = {
  message?: string;
  code?: string;
  stage_id?: string;
  retryable?: boolean;
  created_at?: string;
};

export type PlatformCardStatus =
  | 'pending'
  | 'filling'
  | 'filled'
  | 'unverified'
  | 'unknown'
  | 'failed'
  | 'skipped';

export type PlatformCardAction =
  | 'retry'
  | 'verify_readback'
  | 'confirm_filled'
  | 'confirm_empty'
  | 'confirm_body_missing'
  | 'confirm_cover_missing'
  | 'open_page'
  | 'skip';

export type PlatformCardView = {
  platform: string;
  status: PlatformCardStatus;
  statusLabel: string;
  failureCode: string | null;
  failureKind: 'environment' | 'unknown' | 'content' | null;
  userMessage: string | null;
  recommendedAction:
    | 'none'
    | 'human_confirm'
    | 'verify_readback'
    | 'confirm_body_missing'
    | 'confirm_cover_missing'
    | 'fix_browser'
    | 'retry'
    | 'skip_or_manual';
  availableActions: PlatformCardAction[];
  verificationSource: 'editor' | 'human' | null;
  editorMatched: boolean;
  hasContent: boolean;
  attempts: number;
  attemptsRemaining: number;
  operationId: string | null;
  targetRef: string | null;
  technicalDetail: Record<string, string> | null;
};

export type TaskView = {
  task: Task | null;
  agent?: Agent | null;
  workflow?: WorkflowView;
  stage?: Stage;
  stage_statuses?: Stage[];
  active_artifacts?: Artifact[];
  supervision?: Supervision | null;
  open_gates?: Gate[];
  errors?: TaskError[];
  events?: TaskEvent[];
  tool_operations?: unknown[];
  /** 后端一直在下发，用于判定「真的在跑」还是「已停摆」。 */
  stage_runs?: StageRun[];
  /** 新后端提供时是平台状态唯一真相源；缺失才允许旧任务 fallback。 */
  platform_cards?: PlatformCardView[];
  /** 后端如实暴露"该任务是否已有执行中的 run/recover"（超时观察用）。 */
  run_in_flight?: boolean;
};

/**
 * 返工范围：copy=平台文案局部返工（后端默认）；media=已填平台只重做目标媒体，
 * 保留原平台文案与已填草稿，不重放填充。
 */
export type ReworkScope = 'copy' | 'media';

/** POST /api/tasks/{task_id}/rework 请求体（后端 ReworkTaskRequest，api.py:387）。 */
export type ReworkTaskRequest = {
  /** 1—2000 字；空串会被后端判为无效。 */
  reason: string;
  /** 最多 10 个平台代码；配 scope=media 时必填。 */
  platforms?: string[];
  scope?: ReworkScope;
  /** 一次提交尝试的请求号；服务端原样写入返修回执并回显。 */
  client_request_id?: string;
};

/** 返工受理后的返回：退回进入的阶段 + 最新任务视图 + 本次回执。 */
export type ReworkTaskResponse = {
  rework_stage: string;
  view: TaskView;
  rework_feedback_artifact_id?: string | null;
  execution_epoch?: number;
  client_request_id?: string | null;
};

/** 阶段执行记录。running + 未过期租约 = 后台确实在干活。 */
export type StageRun = {
  stage_run_id: string;
  stage_id: string;
  execution_epoch?: number;
  task_execution_epoch?: number;
  attempt_number?: number;
  status: 'running' | 'succeeded' | 'failed' | 'blocked' | 'expired' | 'in_doubt';
  lease_owner?: string | null;
  lease_expires_at?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
};

export type WorkflowView = {
  version: string;
  stages: Stage[];
};

export type Agent = {
  id: string;
  name: string;
  version?: string;
  mission: string;
  responsibilities?: string[];
  forbidden?: string[];
  stages?: Array<{ id: string; name: string; instructions?: string[] }>;
};

export type AgentsView = { items: Agent[]; count: number };

export type AssistantStatusView = {
  service: 'online' | 'offline' | 'degraded';
  error_code?: string;
  jobs?: Record<string, number>;
  browser: {
    status: 'online' | 'offline';
    session_id: string | null;
    browser?: string | null;
    platforms: Record<
      string,
      {
        state: 'ready' | 'login_required' | 'missing' | 'open_not_editor';
        target_id?: string | null;
        url?: string;
        title?: string;
      }
    >;
  };
  execution_group?: string;
  roles?: Record<string, { state: string; device_id?: string | null; login_kind?: string | null }>;
};

export type ExecutionRoleName = 'browser' | 'media' | 'data' | 'geo';

export type ExecutionRoleState = 'idle' | 'executing' | 'login_required' | 'revoked' | 'offline' | 'unpaired' | 'online' | 'degraded';

export type ExecutionRoleInfo = {
  device_id?: string | null;
  state: ExecutionRoleState;
  login_kind?: string | null;
  last_seen?: number | string | null;
};

export type ExecutionGroupItem = {
  execution_group: string;
  name: string;
  enabled: boolean;
  roles: Partial<Record<ExecutionRoleName, ExecutionRoleInfo>>;
};

export type ExecutionGroupsResponse = {
  items: ExecutionGroupItem[];
};

export type MintPairingCodeRequest = {
  execution_group: string;
  name?: string;
  role: 'browser' | 'media' | 'data';
};

export type MintPairingCodeResponse = {
  code: string;
  expires_at: number | string;
  execution_group: string;
  role: string;
};

export type RevokeRoleResponse = {
  status: string;
  revoked_device_id?: string | null;
  execution_group: string;
  role: string;
};

export type ModelProfile = {
  id: string;
  name: string;
  provider: string;
  base_url: string;
  model: string;
  timeout_seconds: number;
  max_retries: number;
  enabled: boolean;
  credential_configured: boolean;
  connection_status: 'verified' | 'unverified';
  credential_source_profile_id?: string;
  api_key?: string;
  persisted?: boolean;
};

export type ModelAssignments = {
  global_default: string;
  agents: Record<string, string>;
  stages: Record<string, string>;
};

export type ModelSettingsData = {
  revision: number;
  updated_at: string;
  profiles: ModelProfile[];
  assignments: ModelAssignments;
};

export type GeoRecordKind =
  | 'attribution'
  | 'fact'
  | 'question'
  | 'asset'
  | 'prompt'
  | 'content'
  | 'publish'
  | 'diagnostic'
  | 'metric'
  | 'action';

export type GeoRecordStatus =
  | 'draft'
  | 'ready'
  | 'queued'
  | 'running'
  | 'waiting_human'
  | 'completed'
  | 'failed'
  | 'stopped'
  | 'published'
  | 'archived'
  | 'stale';

export type GeoJobStatus =
  | 'draft'
  | 'queued'
  | 'leased'
  | 'running'
  | 'waiting_human'
  | 'completed'
  | 'failed'
  | 'stopped'
  | 'superseded'
  | 'blocked'
  | 'blocked_waiting_account';
export type GeoTemplate = {
  id: string;
  name: string;
  fact_fields: Array<{ key: string; label: string; field_type: 'text' | 'number' | 'date' | 'url'; required: boolean }>;
  compliance_rules: string[];
  test_policy: { default_max_questions: number; manual_review_required: boolean };
  status: 'active' | 'disabled';
  version: number;
};

export type GeoProject = {
  id: number;
  name: string;
  template_id: string;
  objective: string;
  audience: string;
  fact_fields?: GeoTemplate['fact_fields'];
  compliance_rules?: string[];
  status: 'active' | 'archived';
  version: number;
};

export type GeoEvidenceSource = { title: string; url: string };
export type GeoDiagnosticOutcomes = {
  query_succeeded: boolean;
  web_search_enabled: boolean;
  content_retrieved: boolean;
  cited_as_source: boolean;
  brand_mentioned: boolean;
  fact_accuracy: boolean;
  candidate_recommendation: boolean;
  final_recommendation: boolean;
};

export type GeoMachineSignals = {
  sources_captured: boolean | null;
  target_url_match: boolean | null;
  recommendation_signal: boolean | null;
  fact_keyword_signal: boolean | null;
};

export type GeoEvidence = {
  answer: string;
  sources: GeoEvidenceSource[];
  outcomes: GeoDiagnosticOutcomes;
  machine_signals?: GeoMachineSignals;
  evaluation_source?: 'automatic' | 'manual' | string;
  evaluation_schema_version?: number;
  /** v2 口径遗留标记：该记录的 content_retrieved 与现行口径不可比（由回标脚本写入，分数未重算）。 */
  outcome_semantics?: {
    field: string;
    schema_version_at_write: number | null;
    current_schema_version: number;
    provably_legacy: boolean;
    comparable_across_versions: boolean;
    recomputed: boolean;
    note: string;
  };
  manual_review: 'pending' | 'confirmed' | 'rejected';
  human_level: 'L1' | 'L2' | 'L3' | 'none';
  exception_reason: string;
  model_version: string;
  tested_at: string;
  evidence_available: boolean;
};

export type GeoEvidenceUpdate = Omit<
  GeoEvidence,
  'evidence_available' | 'machine_signals' | 'evaluation_source' | 'evaluation_schema_version' | 'outcome_semantics'
>;

export type GeoWorkspaceRecord = {
  id: number;
  project_id: number;
  kind: GeoRecordKind;
  title: string;
  body: string;
  status: GeoRecordStatus;
  metadata: Record<string, unknown> & { evidence?: GeoEvidence };
  relations: number[];
  version: number;
  execution_mode: 'real' | 'simulation' | 'test_fixture';
  created_at: string;
};

export type GeoJob = {
  safety_seal?: string;
  id: number;
  project_id: number;
  job_type: string;
  target_id: number | null;
  payload: Record<string, unknown>;
  status: GeoJobStatus;
  lifecycle_status?: string;
  executable?: boolean | null;
  priority: number;
  error_reason: string;
  superseded_by_job_id?: number | null;
  retry_count: number;
  max_retries: number;
  result: Record<string, unknown>;
  execution_mode: 'real' | 'simulation' | 'test_fixture';
  created_at: string;
  updated_at: string;
  events: Array<{ id: number; event: string; from_status: string; to_status: string; reason: string; created_at: string }>;
};

export type GeoBrowserProfile = { id: number; name: string; created_at: string };
export type GeoAccount = {
  id: number;
  project_id: number;
  platform_type: 'media' | 'model';
  platform: string;
  account_name: string;
  auth_status: 'pending' | 'authorized' | 'expired' | 'error';
  browser_profile_id: number | null;
  last_verified_at: string;
  metadata: Record<string, unknown>;
  created_at: string;
};

export type GeoKeyword = {
  id: number;
  project_id: number;
  brand_name: string;
  industry_term: string;
  aliases: string[];
  notes: string;
  created_at: string;
  updated_at: string;
};

export type GeoKeywordIndex = {
  id: number;
  project_id: number;
  keyword: string;
  search_index: number;
  competition: 'low' | 'medium' | 'high';
  suggestion: string;
  method: 'heuristic';
  is_estimate: true;
  data_source: 'internal_rule';
  created_at: string;
};

export type GeoKeywordExpand = {
  id: number;
  project_id: number;
  seed: string;
  mode: 'ai' | 'manual';
  terms: string[];
  keyword_ids: number[];
  created_at: string;
};

export type IndexingMachineStatus =
  | 'unprobed'
  | 'evidence_found'
  | 'evidence_not_found'
  | 'inconclusive'
  | 'conflict';

export type GeoIndexingCheck = {
  id: number;
  project_id: number;
  title: string;
  target_url: string;
  platform: string;
  is_indexed: boolean;
  // Optional derived work identity; the row's original manual conclusion stays in is_indexed.
  is_primary_check?: boolean;
  primary_check_id?: number;
  related_check_ids?: number[];
  indexing_outcome?: 'indexed' | 'not_indexed' | 'unknown' | 'conflict';
  confirmed_is_indexed?: boolean | null;
  confirmed_check_ids?: number[];
  snippet: string;
  evidence_note: string;
  status: string;
  machine_status?: IndexingMachineStatus | string;
  candidate_status?: IndexingMachineStatus | string;
  candidate_confidence?: number;
  last_probe_job_id?: number | null;
  last_probed_at?: string;
  review_status?: string;
  reviewer_notes?: string;
  reviewed_at?: string;
  reviewed_by?: string;
  ai_recommendation?: IndexingMachineStatus | string;
  ai_confidence?: number;
  ai_reasoning?: string;
  ai_analysis_mode?: 'real_llm' | 'heuristic_fallback' | string;
  ai_flag_priority?: boolean;
  ai_reviewed_at?: string;
  has_screenshot?: boolean;
  evidence_file_url?: string;
  reopen_history?: Array<{
    id: string;
    actor: string;
    reason: string;
    created_at: string;
    previous?: {
      is_indexed: boolean;
      review_status?: string;
      reviewed_by?: string;
      candidate_status?: string;
      evidence_note?: string;
      updated_at?: string;
    };
  }>;
  review_lane?: 'observing' | 'needs_human' | 'pending_probe' | 'final_human' | 'final_system' | 'final_ai' | 'final_legacy';
  review_lane_reason?: string;
  age_days?: number | null;
  audit_state?: '' | 'pending' | 'passed' | 'failed';
  consensus?: null | {
    version: string;
    action: 'finalize' | 'observe' | 'human';
    verdict: string;
    reason: string;
    mode?: 'shadow' | 'auto';
    paths: Array<{
      path: 'deterministic' | 'gemini_text' | 'gemini_vision' | 'jev';
      verdict: string;
      confidence?: number;
      reasoning?: string;
      available: boolean;
    }>;
    highlight_applied?: boolean;
  };
  has_crop?: boolean;
  highlight_applied?: boolean;
  evidence_query_kind?: string;
  evidence_crop_url?: string;
  latest_attempt?: {
    id: number | null;
    engine: string;
    query_text: string;
    matched_rank: number | null;
    serp_results: Array<{
      rank: number;
      title: string;
      url: string;
      is_target_match?: boolean;
    }>;
  };
  topic_hit_platform?: string;
  topic_hit_url?: string;
  topic_hit_rank?: number;
  auto_review_rule?: string;
  created_at: string;
  updated_at: string;
};

export type GeoIndexingAttempt = {
  id: number;
  check_id: number;
  project_id: number;
  job_id: number;
  engine: string;
  machine_status: IndexingMachineStatus | string;
  candidate_url: string;
  candidate_title: string;
  candidate_snippet: string;
  evidence_reference?: string;
  evidence_score: number;
  raw_response: string;
  created_at: string;
};

export type IndexingCheckBatchReviewItem = {
  check_id: number;
  confirmed: true;
  is_indexed: boolean;
  evidence_note: string;
  snippet?: string | null;
};

export type IndexingCheckBatchReviewRequest = {
  items: IndexingCheckBatchReviewItem[];
};

export type IndexingCheckBatchReviewResponse = {
  total: number;
  success_count: number;
  failure_count: number;
  results: Array<Record<string, unknown>>;
  errors: Array<{ check_id: number; error: string }>;
};

export type IndexingCheckReopenRequest = {
  actor: string;
  reason: string;
  expected_reviewed_by: string;
  expected_candidate_status: string;
  expected_updated_at: string;
};

export type RetestInterval = 'D0' | 'D7' | 'D14' | 'D28' | 'D30';

export type GeoRetestPlan = {
  id: number;
  title: string;
  body: string;
  status: GeoRecordStatus;
  metadata: Record<string, unknown>;
  created_at: string;
};

export type GeoMetricsSnapshot = {
  project_id: number;
  total_real_confirmed: number;
  outcomes_summary: GeoDiagnosticOutcomes;
  metric_totals: Record<string, { count: number; total_value: number }>;
  generated_at: string;
};

export type GeoDashboard = {
  project: GeoProject;
  records_by_kind: Record<string, number>;
  records_by_status: Record<string, number>;
  pending_human: number;
  attention: { waiting_human: number; stale: number; evidence_missing: number };
  diagnostic_outcomes: GeoDiagnosticOutcomes;
  diagnostic_evidence_states: Record<string, number>;
  diagnostic_mode_counts: Record<string, number>;
  confirmed_outcomes_count: number;
  metric_totals: Record<string, number>;
  stage_a_counts: { jobs: number };
};

export type GeoModelCitationDetail = {
  question: string;
  source_title: string;
  source_url: string;
};

export type GeoAdoptionMatrixItem = {
  id: number;
  title: string;
  platform: string;
  target_url: string;
  is_indexed: number | boolean | null;
  indexing_outcome?: 'indexed' | 'not_indexed' | 'unknown' | 'conflict';
  primary_check_id?: number;
  related_check_ids?: number[];
  machine_status: string;
  review_status: string;
  model_citations: Record<string, number>;
  pending_model_citations: Record<string, number>;
  citation_details: Record<string, GeoModelCitationDetail[]>;
  total_model_citations: number;
};

export type GeoCockpitMatrixItem = Omit<GeoAdoptionMatrixItem, 'citation_details'>;

export type GeoRetestSampleMetric = {
  hits: number;
  eligible: number;
  hit_rate: number | null;
  wilson95: [number, number] | null;
};

export type GeoCoreRetestSample = {
  question_id: number;
  question_title: string;
  model_name: string;
  interval: Exclude<RetestInterval, 'D0'>;
  scheduled_date: string;
  sample_surface: 'desktop_web';
  requested_trials: 3 | 5;
  metrics: {
    cited_as_source: GeoRetestSampleMetric;
    brand_mentioned: GeoRetestSampleMetric;
  };
};

export type GeoCockpitReport = {
  view: 'cockpit';
  project_id: number;
  generated_at: string;
  indexing_count: number;
  indexing_completed_count: number;
  indexed_rate: number | null;
  total_works_adopted: number;
  model_citation_counts: Record<string, number>;
  model_matched_work_counts?: Record<string, number>;
  brand_mention_counts: Record<string, number>;
  pending_review_count: number;
  adoption_matrix: GeoCockpitMatrixItem[];
  core_retest_sampling?: GeoCoreRetestSample[];
};

export type GeoCitationDetails = {
  view: 'citation_details';
  project_id: number;
  check_id: number;
  model: string;
  citations: GeoModelCitationDetail[];
};

export type GeoOverviewReport = {
  project_id: number;
  keyword_count: number;
  diagnosis_count: number;
  avg_visibility_score: number;
  indexing_count: number;
  indexing_completed_count?: number;
  indexing_queued_count?: number;
  indexing_waiting_human_count?: number;
  indexing_evidence_ready_count?: number;
  indexing_conflict_count?: number;
  indexed_rate: number | null;
  metric_totals: Record<string, { count: number; total_value: number }>;
  retest_due_today: number;
  retest_overdue: number;
  model_citation_counts?: Record<string, number>;
  model_matched_work_counts?: Record<string, number>;
  brand_mention_counts?: Record<string, number>;
  adoption_matrix?: GeoAdoptionMatrixItem[];
  total_works_adopted?: number;
  generated_at: string;
};

export type GeoSyncStatus =
  | 'pending'
  | 'sending'
  | 'retry_wait'
  | 'delivered'
  | 'in_doubt'
  | 'dead';

export type GeoTaskBinding = {
  task_id: string;
  project_id: number;
  status: 'active' | string;
  created_at: string;
  updated_at: string;
};

export type GeoSyncReceipt = {
  message_id?: string;
  created_count?: number;
  updated_count?: number;
  archived_count?: number;
  skipped_existing_count?: number;
  indexing_check_ids?: number[];
  created_record_ids?: number[];
  updated_record_ids?: number[];
  archived_record_ids?: number[];
  skipped_record_ids?: number[];
};

export type GeoRemoteBinding = {
  id: number;
  source_system: string;
  source_task_id: string;
  project_id: number;
  status: string;
  created_at: string;
  updated_at: string;
};

export type GeoRemoteInboxItem = {
  message_id: string;
  project_id: number;
  source_system: string;
  source_task_id: string;
  event_type: string;
  source_revision: number;
  payload_hash: string;
  status: string;
  error: string;
  received_at: string;
  applied_at: string | null;
};

export type GeoRemoteAuditStatus =
  | 'not_bound'
  | 'pending_remote'
  | 'unavailable'
  | 'mismatch'
  | 'confirmed';

export type GeoRemoteAuditState = {
  status: GeoRemoteAuditStatus;
  binding: GeoRemoteBinding | null;
  inbox: GeoRemoteInboxItem[];
  error_code?: string;
};

export type GeoSyncEvent = {
  message_id: string;
  task_id: string;
  project_id: number;
  source_revision: number;
  payload_hash: string;
  payload: Record<string, unknown> & {
    contract_version?: string;
    event_type?: string;
    source_execution_mode?: 'real' | 'simulation' | 'test_fixture';
    occurred_at?: string;
  };
  status: GeoSyncStatus;
  attempt_count: number;
  lease_owner: string | null;
  lease_expires_at: string | null;
  next_attempt_at: string | null;
  last_error_code: string | null;
  last_error: string | null;
  receipt: GeoSyncReceipt | null;
  created_at: string;
  updated_at: string;
  delivered_at: string | null;
};

export type GeoTaskSyncState = {
  binding: GeoTaskBinding | null;
  events: GeoSyncEvent[];
  remote: GeoRemoteAuditState;
};

export type GeoModelAccountRuntime = {
  project_id: number;
  model_name: string;
  account_id: number;
  last_started_at: string;
  last_completed_at: string;
  cooldown_seconds: number;
  consecutive_successes: number;
  consecutive_failures: number;
  captcha_count: number;
  risk_level: string;
  blocked_until: string;
  updated_at: string;
};

export type QuestionClusterQuestion = {
  id?: number | null;
  title: string;
  body?: string;
  variant_type?: 'fixed_baseline' | 'scenario' | 'risk' | 'comparison' | 'source_discovery' | 'brand_awareness' | 'neutral' | 'explicit_brand' | string;
  benchmark_role?: 'fixed_baseline' | 'adaptive' | string;
  brand_mode?: 'brandless_organic' | 'brand_specific' | string;
  evaluation_goal?: 'natural_exposure' | 'brand_perception' | 'risk_detection' | 'source_ranking' | string;
  intent?: 'information' | 'comparison' | 'recommendation' | 'brand' | string;
  status?: string;
  audit_status?: string;
  version?: number;
  subject?: string;
  scenario?: string;
  region?: string;
  temporal?: string;
  cluster_id?: string;
  generation_provenance?: string;
  metadata?: Record<string, unknown>;
  job_count?: number;
  answered_count?: number;
  missing_models?: string[];
  executed_models?: string[];
  target_models?: string[];
};

export type GeoQuestionCluster = {
  cluster_id: string;
  id?: string;
  project_id: number;
  keyword_id?: number | null;
  name?: string;
  brand_name?: string;
  industry_term?: string;
  status: 'pending_review' | 'approved' | 'dispatched' | string;
  audit_status?: string;
  provenance?: string;
  question_count?: number;
  fixed_baseline_count?: number;
  adaptive_count?: number;
  record_ids?: number[];
  questions: QuestionClusterQuestion[];
  last_dispatch?: QuestionClusterDispatchResponse;
  metadata?: Record<string, unknown>;
  created_at?: string;
  updated_at?: string;
};

export type QuestionClusterGeneratePayload = {
  keyword_id?: number | null;
  seed?: string;
  brand_name?: string;
  industry_term?: string;
  target_models?: string[] | null;
  count_per_variant?: number;
  persist_records?: boolean;
};

export type QuestionClusterApprovePayload = {
  approved_by?: string;
  allow_partial?: boolean;
  selected_record_ids?: number[] | null;
};

export type QuestionClusterApproveResponse = {
  cluster_id: string;
  status: string;
  audit_status?: string;
  approved_count: number;
  record_ids?: number[];
  approved_record_ids?: number[];
  approved_at?: string;
  ready?: boolean;
};

export type QuestionClusterDispatchPayload = {
  target_models?: string[];
  dry_run?: boolean;
};

export type QuestionClusterDispatchResponse = {
  cluster_id: string;
  status: string;
  plan_ids: number[];
  job_ids: number[];
  counts: {
    total_questions: number;
    d0_jobs: number;
    d7_jobs: number;
    d14_jobs: number;
    d28_jobs: number;
    created_jobs: number;
    skipped_jobs: number;
  };
  idempotent_receipt: {
    receipt_id: string;
    dispatched_at: string;
    is_idempotent_repeat: boolean;
  };
  questions?: Array<{
    id: number;
    title: string;
    status: string;
    job_count?: number;
    missing_models?: string[];
    executed_models?: string[];
  }>;
  d0_expired?: boolean;
  message?: string;
};

export type GeoCampaign = {
  can_rebind?: boolean;
  id: number;
  campaign_id?: number;
  project_id: number;
  name: string;
  status: 'active' | 'stopped' | 'completed' | string;
  cluster_id: string | null;
  fixed_question_ids: number[];
  adaptive_question_ids: number[];
  target_models: string[];
  account_ids: number[];
  pillar?: string | null;
  budget_total?: number;
  budget_used?: number;
  budget_remaining?: number;
  current_round: number;
  max_rounds: number;
  stop_reason: string | null;
  stop_rules?: Record<string, unknown>;
  anomaly_summary: Array<Record<string, unknown>>;
  history: Array<Record<string, unknown>>;
  notes?: string;
  created_at?: string;
  updated_at?: string;
};

export type CampaignCreatePayload = {
  name: string;
  cluster_id?: string | null;
  fixed_question_ids?: number[];
  adaptive_question_ids?: number[];
  target_models?: string[];
  account_ids?: number[];
  budget_queries?: number;
  max_rounds?: number;
  stop_rules?: Record<string, unknown>;
  notes?: string;
  pillar?: string | null;
};

export type CampaignAdvancePayload = {
  round_limit?: number;
  dry_run?: boolean;
};

/** 真实字段：不传显式指标时走自动派发/聚合路径，round_status 诚实反映本轮
 * 真实完成情况（round_in_progress/no_targets_configured/advanced 等）。 */
export type CampaignAdvanceResponse = {
  campaign_id: number;
  status: string;
  current_round: number;
  round_status?: 'round_in_progress' | 'no_targets_configured' | 'ready_to_advance' | 'advanced' | string;
  dispatched_job_count?: number;
  pending_job_count?: number;
  dry_run?: boolean;
  computed_preview?: Record<string, unknown>;
  budget_used?: number;
  budget_remaining?: number;
  stop_reason: string | null;
  anomalies?: string[];
  candidate_adaptive_questions?: Array<Record<string, unknown>>;
  stopped: boolean;
};

export type ContentPillar = {
  key: string;
  label: string;
};

export type QuestionReviewPayload = {
  action: 'approve' | 'reject';
  reviewer?: string;
};

// ── 内置运营 Agent（/api/operator）─────────────────────────

export type OperatorRunState =
  | 'queued'
  | 'running'
  | 'waiting_dependency'
  | 'waiting_user'
  | 'pausing'
  | 'paused'
  | 'reconciling'
  | 'completed'
  | 'failed'
  | 'cancelled';

export type OperatorActionState =
  | 'planned'
  | 'dispatched'
  | 'running'
  | 'succeeded'
  | 'failed'
  | 'unknown'
  | 'reconciling'
  | 'cancelled';

export type OperatorGoal = 'advance' | 'recover' | 'repair';

export type OperatorPlatformAccount = {
  account_id: string;
  display_name?: string;
};

/** 交办范围；字段与 operator_contract.normalize_scope 一一对应。 */
export type OperatorScope = {
  allow_draft_fill?: boolean;
  platforms?: string[];
  platform_accounts?: Record<string, OperatorPlatformAccount>;
  repair?: {
    enabled: boolean;
    allowed_paths: string[];
    test_profiles: string[];
  };
};

export type OperatorRun = {
  run_id: string;
  session_id: string;
  task_id: string;
  execution_epoch: number;
  goal: OperatorGoal | string;
  scope: OperatorScope;
  state: OperatorRunState;
  state_revision: number;
  grant_id?: string | null;
  stop_reason?: string | null;
  wake_at?: string | null;
  owner_user_id?: string;
  created_at: string;
  updated_at: string;
};

export type OperatorGrant = {
  grant_id: string;
  run_id: string;
  task_id: string;
  owner_user_id?: string;
  execution_epoch: number;
  allowed_tools: string[];
  platform_accounts: Record<string, OperatorPlatformAccount>;
  artifact_binding?: Record<string, unknown>;
  issued_at: string;
  expires_at: string;
  revoked_at?: string | null;
  revision: number;
  source_message_id?: string | null;
  scope_digest?: string;
  active?: boolean;
};

export type OperatorAction = {
  action_id: string;
  run_id?: string;
  task_id?: string;
  tool: string;
  state: OperatorActionState;
  params: Record<string, unknown>;
  result: unknown;
  error: unknown;
  evidence_refs: string[];
  attempts?: number;
  created_at: string;
  updated_at: string;
};

export type OperatorEvent = {
  event_id?: string;
  run_id?: string;
  sequence: number;
  event_type: string;
  payload: Record<string, unknown>;
  created_at: string;
};

export type OperatorBudget = {
  run_id?: string;
  dimension: string;
  budget_version: number;
  limit_value: number;
  reserved: number;
  used: number;
  updated_at: string;
};

export type OperatorReadiness = {
  platform: string;
  account_id: string;
  confirmed: boolean;
  valid: boolean;
  browser_session_generation: string | null;
};

export type OperatorSession = {
  session_id: string;
  owner_user_id: string;
  client_request_id: string;
  created_at: string;
  updated_at: string;
};

export type OperatorMessage = {
  message_id: string;
  session_id: string;
  owner_user_id?: string;
  client_request_id?: string;
  role: 'user' | 'assistant' | 'system' | string;
  text_redacted: string;
  truncated?: 0 | 1;
  created_at: string;
};

export type OperatorMessageResponse = {
  message: OperatorMessage;
  created: boolean;
  task_id?: string;
  clarification?: string;
};

export type OperatorSessionResponse = {
  session: OperatorSession;
  created: boolean;
};

export type OperatorRunResponse = {
  run: OperatorRun;
  grant: OperatorGrant | null;
  created: boolean;
  reused: boolean;
};

export type OperatorControlsResponse = {
  run: OperatorRun;
  already?: boolean;
};

export type OperatorTakeoverResponse = {
  run: OperatorRun;
  released: boolean;
  message: string;
};

export type OperatorRevokeResponse = {
  grant: OperatorGrant;
  run: OperatorRun;
};

export type OperatorRunTaskError = {
  code?: string | null;
  stage_id?: string | null;
  message?: string | null;
};

/** GET /api/operator/runs/{run_id}：服务端快照，动作状态的唯一真相源。 */
export type OperatorRunView = {
  run: OperatorRun;
  grant: OperatorGrant | null;
  actions: OperatorAction[];
  budgets: Record<string, OperatorBudget>;
  events: OperatorEvent[];
  task: Task | null;
  open_gates: Gate[];
  platform_cards?: PlatformCardView[] | null;
  errors: OperatorRunTaskError[];
  readiness: OperatorReadiness[];
};

export type OperatorToolSpec = {
  name: string;
  mutating: boolean;
  side_effect: 'none' | 'possible' | 'confirmed' | string;
  requires_grant: boolean;
  requires_readiness?: boolean;
  requires_repair_scope?: boolean;
  local?: boolean;
};

export type OperatorCapabilities = {
  enabled: boolean;
  protocol_version: number;
  tools: OperatorToolSpec[];
};
