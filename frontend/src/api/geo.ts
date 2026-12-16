import useSWR from 'swr';
import { useGeoPages } from './useGeoPages';
export { readCitationBody } from './citationBody';
import { normalizeGeoAttribution } from '../utils/geoFeedback';
import { fetcher } from './fetcher';
import { appUrl } from './appUrl';
import type {
  CampaignAdvancePayload,
  CampaignAdvanceResponse,
  CampaignCreatePayload,
  GeoAccount,
  GeoBrowserProfile,
  GeoCampaign,
  GeoCockpitReport,
  GeoCitationDetails,
  GeoDashboard,
  GeoEvidenceUpdate,
  GeoIndexingCheck,
  GeoJob,
  GeoKeyword,
  GeoKeywordExpand,
  GeoKeywordIndex,
  GeoMetricsSnapshot,
  GeoModelAccountRuntime,
  GeoOverviewReport,
  GeoProject,
  GeoQuestionCluster,
  GeoRecordKind,
  GeoRecordStatus,
  GeoRetestPlan,
  GeoTemplate,
  GeoWorkspaceRecord,
  IndexingCheckBatchReviewRequest,
  IndexingCheckBatchReviewResponse,
  IndexingCheckReopenRequest,
  RetestInterval,
  QuestionClusterApprovePayload,
  QuestionClusterApproveResponse,
  QuestionClusterGeneratePayload,
  ContentPillar,
  QuestionClusterDispatchPayload,
  QuestionClusterDispatchResponse,
  QuestionReviewPayload,
} from './types';

const GEO_API_BASE = '/api/geo';
const GEO_TEMPLATES_PATH = '/api/geo/templates';
const GEO_PROJECTS_PATH = '/api/geo/projects';

const geoPath = (suffix: string) => `${GEO_API_BASE}${suffix}`;
const jsonBody = (value?: unknown): RequestInit => ({
  method: 'POST',
  ...(value === undefined ? {} : { body: JSON.stringify(value) }),
});

export function useGeoTemplates(enabled = true) {
  return useSWR<GeoTemplate[]>(enabled ? GEO_TEMPLATES_PATH : null, fetcher, { shouldRetryOnError: false });
}

export function useGeoProjects() {
  return useSWR<GeoProject[]>(GEO_PROJECTS_PATH, fetcher, { shouldRetryOnError: false });
}

export function useGeoDashboard(projectId: number | null) {
  return useSWR<GeoDashboard>(
    projectId ? geoPath(`/projects/${projectId}/dashboard`) : null,
    fetcher,
    { refreshInterval: 10000, shouldRetryOnError: false },
  );
}

export function useGeoRecords(projectId: number | null, kind?: GeoRecordKind) {
  return useGeoPages<GeoWorkspaceRecord>(
    projectId ? geoPath(`/projects/${projectId}/records`) : null,
    { kind },
  );
}

export function useGeoRecord(recordId: number | null) {
  return useSWR<GeoWorkspaceRecord>(
    recordId ? geoPath(`/records/${recordId}`) : null,
    fetcher,
    { refreshInterval: 0, revalidateOnFocus: false, shouldRetryOnError: false },
  );
}

export function useGeoKeywords(projectId: number | null) {
  return useSWR<GeoKeyword[]>(
    projectId ? geoPath(`/projects/${projectId}/keywords`) : null,
    fetcher,
    { shouldRetryOnError: false },
  );
}

export function useGeoKeywordIndex(projectId: number | null) {
  return useSWR<GeoKeywordIndex[]>(
    projectId ? geoPath(`/projects/${projectId}/keyword-index`) : null,
    fetcher,
    { shouldRetryOnError: false },
  );
}

export function useGeoKeywordExpands(projectId: number | null) {
  return useSWR<GeoKeywordExpand[]>(
    projectId ? geoPath(`/projects/${projectId}/keyword-expands`) : null,
    fetcher,
    { shouldRetryOnError: false },
  );
}

export function useGeoBrowserProfiles(enabled = true) {
  return useSWR<GeoBrowserProfile[]>(enabled ? geoPath('/browser-profiles') : null, fetcher, { shouldRetryOnError: false });
}

export function useGeoAccounts(projectId: number | null) {
  return useSWR<GeoAccount[]>(
    projectId ? geoPath(`/projects/${projectId}/accounts`) : null,
    fetcher,
    { refreshInterval: 0, revalidateOnFocus: false, shouldRetryOnError: false },
  );
}

export function useGeoJobs(projectId: number | null, status?: string) {
  return useGeoPages<GeoJob>(
    projectId ? geoPath(`/projects/${projectId}/jobs`) : null,
    { job_type: 'model_query', status },
    6000,
  );
}

export function useGeoIndexingChecks(projectId: number | null) {
  return useSWR<GeoIndexingCheck[]>(
    projectId ? geoPath(`/projects/${projectId}/indexing-checks`) : null,
    fetcher,
    { refreshInterval: 0, revalidateOnFocus: false, shouldRetryOnError: false },
  );
}

export function useGeoRetestPlans(projectId: number | null) {
  return useSWR<{ retest_plans: GeoRetestPlan[] }>(
    projectId ? geoPath(`/projects/${projectId}/retest-plans`) : null,
    fetcher,
    { refreshInterval: 0, revalidateOnFocus: false, shouldRetryOnError: false },
  );
}

export function useGeoMetricsSnapshot(projectId: number | null) {
  return useSWR<GeoMetricsSnapshot>(
    projectId ? geoPath(`/projects/${projectId}/metrics/snapshot`) : null,
    fetcher,
    { refreshInterval: 0, revalidateOnFocus: false, shouldRetryOnError: false },
  );
}

export function useGeoOverviewReport(projectId: number | null) {
  return useSWR<GeoOverviewReport>(
    projectId ? geoPath(`/projects/${projectId}/reports/overview`) : null,
    fetcher,
    { refreshInterval: 0, revalidateOnFocus: false, shouldRetryOnError: false },
  );
}

const isObject = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === 'object' && !Array.isArray(value);
const isNumberMap = (value: unknown): boolean =>
  isObject(value) && Object.values(value).every((entry) => typeof entry === 'number' && Number.isFinite(entry));
const isCountMap = (value: unknown): boolean =>
  isObject(value) && Object.values(value).every((entry) =>
    typeof entry === 'number' && Number.isSafeInteger(entry) && entry >= 0);
const isFiniteNumber = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value);

function isSampleMetric(value: unknown, requested: number): boolean {
  if (!isObject(value)) return false;
  const { hits, eligible, hit_rate, wilson95 } = value;
  if (!isFiniteNumber(hits) || !isFiniteNumber(eligible) || !Number.isInteger(hits) ||
      !Number.isInteger(eligible) || hits < 0 || hits > eligible || eligible > requested) return false;
  if (eligible === 0) return hit_rate === null && wilson95 === null;
  return isFiniteNumber(hit_rate) && hit_rate >= 0 && hit_rate <= 1 &&
    Array.isArray(wilson95) && wilson95.length === 2 && wilson95.every(isFiniteNumber) &&
    wilson95[0] >= 0 && wilson95[1] <= 1 && wilson95[0] <= wilson95[1];
}

function isCoreRetestSample(value: unknown): boolean {
  return isObject(value) && isFiniteNumber(value.question_id) && Number.isSafeInteger(value.question_id) &&
    value.question_id > 0 && typeof value.question_title === 'string' &&
    typeof value.model_name === 'string' && value.model_name !== '' &&
    ['D7', 'D14', 'D28', 'D30'].includes(value.interval as string) &&
    typeof value.scheduled_date === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(value.scheduled_date) &&
    value.sample_surface === 'desktop_web' && (value.requested_trials === 3 || value.requested_trials === 5) &&
    isObject(value.metrics) && isSampleMetric(value.metrics.cited_as_source, value.requested_trials) &&
    isSampleMetric(value.metrics.brand_mentioned, value.requested_trials);
}

function validateCockpit(value: unknown, projectId: number): GeoCockpitReport {
  if (!isObject(value) || value.view !== 'cockpit' || value.project_id !== projectId ||
      typeof value.generated_at !== 'string' ||
      !['indexing_count', 'indexing_completed_count', 'total_works_adopted', 'pending_review_count']
        .every((key) => isFiniteNumber(value[key])) ||
      !(value.indexed_rate === null || isFiniteNumber(value.indexed_rate)) ||
      !isNumberMap(value.model_citation_counts) || !isNumberMap(value.brand_mention_counts) ||
      (value.model_matched_work_counts !== undefined && !isCountMap(value.model_matched_work_counts)) ||
      (value.core_retest_sampling !== undefined &&
        (!Array.isArray(value.core_retest_sampling) || !value.core_retest_sampling.every(isCoreRetestSample))) ||
      !Array.isArray(value.adoption_matrix) || !value.adoption_matrix.every((item: unknown) =>
        isObject(item) && isFiniteNumber(item.id) &&
        typeof item.title === 'string' && typeof item.platform === 'string' &&
        typeof item.target_url === 'string' &&
        (item.is_indexed === null || typeof item.is_indexed === 'boolean' || isFiniteNumber(item.is_indexed)) &&
        (item.indexing_outcome === undefined ||
          ['indexed', 'not_indexed', 'unknown', 'conflict'].includes(item.indexing_outcome as string)) &&
        (item.primary_check_id === undefined || isFiniteNumber(item.primary_check_id)) &&
        (item.related_check_ids === undefined ||
          (Array.isArray(item.related_check_ids) && item.related_check_ids.every(isFiniteNumber))) &&
        typeof item.machine_status === 'string' && typeof item.review_status === 'string' &&
        isNumberMap(item.model_citations) && isNumberMap(item.pending_model_citations) &&
        isFiniteNumber(item.total_model_citations) && !('citation_details' in item))) {
    throw new Error('GEO 驾驶舱接口返回不兼容或错误项目的数据');
  }
  return value as unknown as GeoCockpitReport;
}

export function useGeoCockpitReport(projectId: number | null) {
  return useSWR<GeoCockpitReport>(
    projectId ? geoPath(`/projects/${projectId}/reports/overview?view=cockpit`) : null,
    async (url: string) => validateCockpit(await fetcher(url), projectId!),
    { refreshInterval: 0, revalidateOnFocus: false, shouldRetryOnError: false },
  );
}

export async function getGeoCitationDetails(projectId: number, checkId: number, model: string): Promise<GeoCitationDetails> {
  const query = new URLSearchParams({ view: 'citation_details', check_id: String(checkId), model });
  const value: unknown = await fetcher(geoPath(`/projects/${projectId}/reports/overview?${query}`));
  if (!isObject(value) || value.view !== 'citation_details' || value.project_id !== projectId ||
      value.check_id !== checkId || value.model !== model || !Array.isArray(value.citations) ||
      !value.citations.every((item: unknown) => isObject(item) && typeof item.question === 'string' &&
        typeof item.source_title === 'string' && typeof item.source_url === 'string')) {
    throw new Error('GEO 来源证据接口返回不兼容或错误身份的数据');
  }
  return value as unknown as GeoCitationDetails;
}

export interface GeoClaimReview {
  id: number;
  diagnostic_record_id: number;
  claim_id: string;
  source_id: number;
  paragraph_number: number;
  review_status: string;
  third_party_p: number;
  assertion_type: string;
  assertion_confidence: number;
  reason: string;
  human_verdict: string;
  human_note: string;
  quote: string;
  source_title: string;
}

export function useGeoClaimReviews(projectId: number | null) {
  return useSWR<GeoClaimReview[]>(
    projectId ? geoPath(`/projects/${projectId}/claim-reviews`) : null,
    fetcher,
    { refreshInterval: 0, revalidateOnFocus: false, shouldRetryOnError: false },
  );
}

export async function annotateGeoClaimReview(projectId: number, reviewId: number, payload: { verdict: string; note: string }) {
  return fetcher(geoPath(`/projects/${projectId}/claim-reviews/${reviewId}/annotate`), jsonBody(payload)) as Promise<GeoClaimReview>;
}

export async function createGeoTemplate(payload: {
  name: string;
  fact_fields: GeoTemplate['fact_fields'];
  compliance_rules: string[];
  test_policy: GeoTemplate['test_policy'];
}) {
  return fetcher(GEO_TEMPLATES_PATH, jsonBody(payload)) as Promise<GeoTemplate>;
}

export async function updateGeoTemplate(templateId: string, payload: Partial<Omit<GeoTemplate, 'id' | 'version'>>) {
  return fetcher(`${GEO_TEMPLATES_PATH}/${encodeURIComponent(templateId)}`, {
    method: 'PUT',
    body: JSON.stringify(payload),
  }) as Promise<GeoTemplate>;
}

export async function deleteGeoTemplate(templateId: string) {
  return fetcher(`${GEO_TEMPLATES_PATH}/${encodeURIComponent(templateId)}`, {
    method: 'DELETE',
  }) as Promise<null>;
}

export async function createGeoProject(payload: { name: string; template_id: string; objective: string; audience: string }) {
  return fetcher(GEO_PROJECTS_PATH, jsonBody(payload)) as Promise<GeoProject>;
}

export async function updateGeoProject(projectId: number, payload: Partial<Pick<GeoProject, 'name' | 'objective' | 'audience' | 'status'>>) {
  return fetcher(`${GEO_PROJECTS_PATH}/${projectId}`, {
    method: 'PUT',
    body: JSON.stringify(payload),
  }) as Promise<GeoProject>;
}

export async function deleteGeoProject(projectId: number) {
  return fetcher(`${GEO_PROJECTS_PATH}/${projectId}`, {
    method: 'DELETE',
  }) as Promise<null>;
}

export async function createGeoRecord(
  projectId: number,
  payload: { kind: GeoRecordKind; title: string; body?: string; status?: GeoRecordStatus; metadata?: Record<string, unknown>; relations?: number[] },
) {
  return fetcher(geoPath(`/projects/${projectId}/records`), jsonBody(payload)) as Promise<GeoWorkspaceRecord>;
}

export async function updateGeoRecord(
  recordId: number,
  payload: Partial<Pick<GeoWorkspaceRecord, 'title' | 'body' | 'metadata' | 'relations'>>,
) {
  return fetcher(geoPath(`/records/${recordId}`), {
    method: 'PUT',
    body: JSON.stringify(payload),
  }) as Promise<GeoWorkspaceRecord>;
}

export async function updateGeoRecordStatus(recordId: number, status: GeoRecordStatus, reason = '') {
  return fetcher(geoPath(`/records/${recordId}`), {
    method: 'PATCH',
    body: JSON.stringify({ status, reason }),
  }) as Promise<GeoWorkspaceRecord>;
}

export async function getGeoRecordVersions(recordId: number) {
  return fetcher(geoPath(`/records/${recordId}/versions`)) as Promise<{
    record_id: number;
    count: number;
    versions: Array<Record<string, unknown>>;
  }>;
}

export async function createGeoTestRun(
  projectId: number,
  payload: { question_id: number; model_name: string; max_questions?: number },
) {
  return fetcher(geoPath(`/projects/${projectId}/test-runs`), jsonBody(payload)) as Promise<GeoWorkspaceRecord>;
}

export async function createGeoTestBatch(
  projectId: number,
  payload: {
    name: string;
    round_number: number;
    model_name: string;
    question_ids: number[];
    account_id?: number;
    platform?: string;
    auto_queue: boolean;
  },
) {
  return fetcher(geoPath(`/projects/${projectId}/test-batches`), jsonBody(payload)) as Promise<{
    batch_id: string;
    name: string;
    round_number: number;
    model_name: string;
    records: GeoWorkspaceRecord[];
    jobs: GeoJob[];
  }>;
}

export async function createGeoKeyword(projectId: number, payload: { brand_name: string; industry_term?: string; aliases?: string[]; notes?: string }) {
  return fetcher(geoPath(`/projects/${projectId}/keywords`), jsonBody(payload)) as Promise<GeoKeyword>;
}

export async function getGeoKeyword(keywordId: number) {
  return fetcher(geoPath(`/keywords/${keywordId}`)) as Promise<GeoKeyword>;
}

export async function updateGeoKeyword(keywordId: number, payload: Partial<Pick<GeoKeyword, 'brand_name' | 'industry_term' | 'aliases' | 'notes'>>) {
  return fetcher(geoPath(`/keywords/${keywordId}`), {
    method: 'PUT',
    body: JSON.stringify(payload),
  }) as Promise<GeoKeyword>;
}

export async function deleteGeoKeyword(keywordId: number) {
  return fetcher(geoPath(`/keywords/${keywordId}`), {
    method: 'DELETE',
  }) as Promise<null>;
}

export async function createGeoKeywordIndex(projectId: number, keyword: string) {
  return fetcher(geoPath(`/projects/${projectId}/keyword-index`), jsonBody({ keyword })) as Promise<GeoKeywordIndex>;
}

export async function createGeoKeywordExpand(projectId: number, payload: { seed: string; mode?: 'ai' | 'manual'; count?: number; terms?: string[]; persist_keywords?: boolean }) {
  return fetcher(geoPath(`/projects/${projectId}/keyword-expands`), jsonBody(payload)) as Promise<GeoKeywordExpand>;
}

export async function expandGeoKeywordTitles(keywordId: number, payload: { count?: number; persist_questions?: boolean }) {
  return fetcher(geoPath(`/keywords/${keywordId}/expand-titles`), jsonBody(payload)) as Promise<{
    keyword_id: number;
    titles: string[];
    question_ids: number[];
  }>;
}

export async function createGeoBrowserProfile(payload: { name: string; profile_dir?: string }) {
  return fetcher(geoPath('/browser-profiles'), jsonBody(payload)) as Promise<GeoBrowserProfile>;
}

export async function createGeoAccount(
  projectId: number,
  payload: { platform_type: 'media' | 'model'; platform: string; account_name: string; browser_profile_id?: number; metadata?: Record<string, unknown> },
) {
  return fetcher(geoPath(`/projects/${projectId}/accounts`), jsonBody(payload)) as Promise<GeoAccount>;
}

export async function updateGeoAccount(accountId: number, payload: { auth_status: GeoAccount['auth_status']; metadata?: Record<string, unknown> }) {
  return fetcher(geoPath(`/accounts/${accountId}`), {
    method: 'PATCH',
    body: JSON.stringify(payload),
  }) as Promise<GeoAccount>;
}

export async function launchGeoAccountLogin(projectId: number, accountId: number) {
  return fetcher(geoPath(`/projects/${projectId}/accounts/${accountId}/launch-login`), jsonBody()) as Promise<Record<string, unknown>>;
}

export async function checkGeoAccountStatus(projectId: number, accountId: number) {
  return fetcher(geoPath(`/projects/${projectId}/accounts/${accountId}/check-status`), jsonBody()) as Promise<Record<string, unknown>>;
}

export async function createGeoModelQueryTask(
  projectId: number,
  payload: { question_id: number; model_name: string; account_id: number; round_number?: number; is_web_search?: boolean; batch_name?: string; priority?: number; auto_dispatch?: boolean },
) {
  return fetcher(geoPath(`/projects/${projectId}/model-query-tasks`), jsonBody(payload)) as Promise<{
    record: GeoWorkspaceRecord;
    job: GeoJob;
  }>;
}

export async function getGeoJob(jobId: number) {
  return fetcher(geoPath(`/jobs/${jobId}`)) as Promise<GeoJob>;
}

export async function executeGeoModelQuery(jobId: number, priority = 100) {
  return fetcher(geoPath(`/jobs/${jobId}/execute-model-query`), jsonBody({ priority })) as Promise<GeoJob>;
}
export const approveModelQueryJob = executeGeoModelQuery;
export const executeModelQueryJob = executeGeoModelQuery;

export async function resumeGeoModelQuery(jobId: number) {
  return fetcher(geoPath(`/jobs/${jobId}/resume-model-query`), jsonBody()) as Promise<GeoJob>;
}

export async function stopGeoJob(jobId: number, reason = '人工停止') {
  return fetcher(geoPath(`/jobs/${jobId}/stop`), jsonBody({ reason })) as Promise<GeoJob>;
}

export async function retryGeoJob(jobId: number) {
  return fetcher(geoPath(`/jobs/${jobId}/retry`), jsonBody()) as Promise<GeoJob>;
}

export async function saveGeoEvidence(recordId: number, evidence: GeoEvidenceUpdate) {
  const payload = {
    answer: evidence.answer,
    sources: evidence.sources,
    outcomes: evidence.outcomes,
    manual_review: evidence.manual_review,
    human_level: evidence.human_level,
    exception_reason: evidence.exception_reason,
    model_version: evidence.model_version,
    tested_at: evidence.tested_at,
    evidence_reference: '',
  };
  return fetcher(geoPath(`/test-runs/${recordId}/evidence`), {
    method: 'PUT',
    body: JSON.stringify(payload),
  }) as Promise<GeoWorkspaceRecord>;
}

export function geoEvidenceFileUrl(recordId: number) {
  return appUrl(geoPath(`/test-runs/${recordId}/evidence-file`));
}

export function geoIndexingEvidenceUrl(checkId: number, options?: { kind?: 'crop' | 'full' | string; download?: boolean | number }) {
  const params = new URLSearchParams();
  if (options?.kind) {
    params.set('kind', options.kind);
  }
  if (options?.download) {
    params.set('download', '1');
  }
  const query = params.toString();
  return appUrl(geoPath(`/indexing-checks/${checkId}/evidence-file${query ? `?${query}` : ''}`));
}

export async function createGeoIndexingCheck(projectId: number, payload: { title: string; target_url?: string; platform?: string }) {
  return fetcher(geoPath(`/projects/${projectId}/indexing-checks`), jsonBody(payload)) as Promise<GeoIndexingCheck>;
}

export async function executeGeoIndexingCheck(checkId: number, priority = 0) {
  return fetcher(geoPath(`/indexing-checks/${checkId}/execute`), jsonBody({ priority })) as Promise<{ job: GeoJob; check: GeoIndexingCheck } | GeoIndexingCheck>;
}
export const executeIndexingProbe = executeGeoIndexingCheck;
export const enqueueIndexingProbe = executeGeoIndexingCheck;

export async function batchReviewIndexingChecks(payload: IndexingCheckBatchReviewRequest) {
  return fetcher(geoPath('/indexing-checks/batch-review'), jsonBody(payload)) as Promise<IndexingCheckBatchReviewResponse>;
}

export async function reopenGeoIndexingCheck(checkId: number, payload: IndexingCheckReopenRequest) {
  return fetcher(geoPath(`/indexing-checks/${checkId}/reopen`), jsonBody(payload)) as Promise<GeoIndexingCheck>;
}

export async function getGeoIndexingCheck(checkId: number) {
  return fetcher(geoPath(`/indexing-checks/${checkId}`)) as Promise<GeoIndexingCheck>;
}

export async function reviewGeoIndexingCheck(
  checkId: number,
  payload: { confirmed: true; is_indexed: boolean; evidence_note: string; snippet?: string },
) {
  return fetcher(geoPath(`/indexing-checks/${checkId}/review`), {
    method: 'PUT',
    body: JSON.stringify(payload),
  }) as Promise<GeoIndexingCheck>;
}

export async function aiConfirmGeoIndexingCheck(checkId: number) {
  return fetcher(geoPath(`/indexing-checks/${checkId}/ai-confirm`), jsonBody()) as Promise<GeoIndexingCheck>;
}

export async function auditGeoIndexingCheck(checkId: number, payload: { passed: boolean; note: string }) {
  return fetcher(geoPath(`/indexing-checks/${checkId}/audit`), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  }) as Promise<GeoIndexingCheck>;
}

export async function createGeoRetestPlan(payload: {
  publish_record_id: number;
  intervals?: RetestInterval[];
  model_names?: string[];
  account_ids?: number[];
  question_id?: number;
  auto_dispatch?: boolean;
}) {
  return fetcher(geoPath('/retest-plans'), jsonBody(payload)) as Promise<{
    status: string;
    publish_record_id: number;
    created_plans: Array<{ id: number; interval: string; scheduled_date: string; title: string; existing: boolean }>;
  }>;
}

export async function bindGeoRetestPlan(
  planId: number,
  payload: { question_id: number; account_ids: number[] },
) {
  return fetcher(geoPath(`/retest-plans/${planId}/bind`), jsonBody(payload)) as Promise<{
    id: number;
    status: string;
    dispatch_state: string;
    question_id: number;
    account_ids: number[];
  }>;
}

export interface GeoAttributionAnalysis {
  record_id: number;
  attribution_status: string;
  attribution_summary?: string;
  missing_features?: string[];
  source_distribution?: Record<string, unknown>;
  recommended_optimizations?: string[];
  [key: string]: unknown;
}

export async function getGeoAttribution(recordId: number): Promise<GeoAttributionAnalysis> {
  return normalizeGeoAttribution(await fetcher(geoPath(`/test-runs/${recordId}/attribution`)));
}

export async function analyzeGeoAttribution(recordId: number): Promise<GeoAttributionAnalysis> {
  return normalizeGeoAttribution(await fetcher(geoPath(`/test-runs/${recordId}/analyze-attribution`), jsonBody()));
}

export interface GeoCitationSource {
  id: number;
  project_id: number;
  diagnostic_record_id: number;
  job_id: number;
  model_name: string;
  source_rank: number;
  raw_title: string;
  clean_title: string;
  url: string;
  domain: string;
  platform_tag: string;
  media_type: string;
  first_seen_at: string;
}

export interface GeoCitationBodyFetchStatus {
  state?: string;
  enabled?: boolean | number;
  paused_reason?: string | null;
  pause?: {
    reason: string | null;
    is_safety_pause: boolean | null;
    recorded_at: string | null;
    started_at: null;
    duration_seconds: null;
    time_basis: 'control_updated_at_not_pause_start' | 'unknown';
  };
  coverage?: {
    known_pending: number | null;
    known_running: number | null;
    unscanned: null;
    complete: null;
    scope: 'persisted_article_identities';
    data_scope: 'database_platform';
    platform_tag: 'wechat' | 'toutiao';
  };
  body_availability?: {
    denominator: number | null;
    full: number | null;
    partial: number | null;
    unavailable: number | null;
    unknown: number | null;
    rate: number | null;
    scope: 'persisted_article_identities';
    data_scope: 'database_platform';
    platform_tag: 'wechat' | 'toutiao';
  };
}

export interface GeoCitationSummary {
  project_id: number;
  total_sources: number;
  platform_distribution: Array<{ platform_tag: string; count: number; ratio: number }>;
  top_domains: Array<{ domain: string; count: number; ratio: number }>;
  body_fetch_status?: {
    scope: 'execution_node_global';
    observed_at: string;
    wechat?: GeoCitationBodyFetchStatus;
    toutiao?: GeoCitationBodyFetchStatus;
  };
  generated_at: string;
}

export interface GeoCitationTopicProposal {
  [key: string]: unknown;
  semantic_review?: {status: string; [key: string]: unknown};
  source_claims?: Array<Record<string, unknown>>;
  verification_questions?: Array<{claim_ids: string[]; question: string}>;
  topic_title: string;
  must_contain_keywords: string[];
  recommended_structure: string[];
  target_channels: string[];
  content_gaps: string[];
  status: string;
  analysis_mode: 'real_llm' | 'heuristic_fallback' | string;
  provider?: string | null;
  model?: string | null;
  prompt_version?: string;
  evaluated_at?: string;
  error?: string | null;
}

export function useGeoCitationSources(projectId: number | null, diagnosticRecordId?: number | null) {
  const query = diagnosticRecordId ? `?diagnostic_record_id=${diagnosticRecordId}` : '';
  return useSWR<GeoCitationSource[]>(
    projectId ? geoPath(`/projects/${projectId}/citation-sources${query}`) : null,
    fetcher,
    { shouldRetryOnError: false },
  );
}

export function useGeoCitationSummary(projectId: number | null) {
  return useSWR<GeoCitationSummary>(
    projectId ? geoPath(`/projects/${projectId}/citation-summary`) : null,
    fetcher,
    { shouldRetryOnError: false },
  );
}

export async function buildGeoCitationTopicProposal(recordId: number): Promise<GeoCitationTopicProposal> {
  return fetcher(geoPath(`/test-runs/${recordId}/citation-topic-proposal`), jsonBody()) as Promise<GeoCitationTopicProposal>;
}

export function geoExportUrl(projectId: number, format: 'json' | 'csv' | 'zip', includeHistory = false) {
  const query = new URLSearchParams({ format, include_history: includeHistory ? '1' : '0' });
  return appUrl(geoPath(`/projects/${projectId}/export?${query.toString()}`));
}

export function useGeoModelAccountRuntimes(projectId: number | null) {
  return useSWR<GeoModelAccountRuntime[]>(
    projectId ? geoPath(`/projects/${projectId}/model-account-runtimes`) : null,
    fetcher,
    { shouldRetryOnError: false }
  );
}
export const useGeoAccountRuntime = useGeoModelAccountRuntimes;

export async function listModelAccountRuntimes(projectId: number) {
  return fetcher(geoPath(`/projects/${projectId}/model-account-runtimes`)) as Promise<GeoModelAccountRuntime[]>;
}
export const getModelAccountRuntimes = listModelAccountRuntimes;

export async function listQuestionClusters(projectId: number) {
  return fetcher(geoPath(`/projects/${projectId}/question-clusters`)) as Promise<GeoQuestionCluster[]>;
}

export function useGeoQuestionClusters(projectId: number | null) {
  return useSWR<GeoQuestionCluster[]>(
    projectId ? geoPath(`/projects/${projectId}/question-clusters`) : null,
    fetcher,
    { refreshInterval: 5000, shouldRetryOnError: false },
  );
}

export async function generateQuestionCluster(projectId: number, payload: QuestionClusterGeneratePayload) {
  return fetcher(geoPath(`/projects/${projectId}/question-clusters`), jsonBody(payload)) as Promise<GeoQuestionCluster>;
}
export const createQuestionCluster = generateQuestionCluster;

export async function approveQuestionCluster(clusterId: string, payload?: QuestionClusterApprovePayload) {
  return fetcher(geoPath(`/question-clusters/${clusterId}/approve`), jsonBody(payload || {})) as Promise<QuestionClusterApproveResponse>;
}

export async function dispatchQuestionCluster(clusterId: string, payload?: QuestionClusterDispatchPayload) {
  return fetcher(geoPath(`/question-clusters/${clusterId}/dispatch`), jsonBody(payload || {})) as Promise<QuestionClusterDispatchResponse>;
}
export type {
  GeoQuestionCluster,
  QuestionClusterApproveResponse,
  QuestionClusterDispatchPayload,
  QuestionClusterDispatchResponse,
};

export function useGeoCampaigns(projectId: number | null) {
  return useSWR<GeoCampaign[]>(projectId ? geoPath(`/projects/${projectId}/campaigns`) : null, fetcher, { refreshInterval: 5000, shouldRetryOnError: false });
}

export async function bindCampaign(campaignId: number, payload: { fixed_question_ids: number[]; account_ids: number[] }) {
  return fetcher(geoPath(`/campaigns/${campaignId}/bind`), jsonBody(payload)) as Promise<GeoCampaign>;
}

export async function createCampaign(projectId: number, payload: CampaignCreatePayload) {
  return fetcher(geoPath(`/projects/${projectId}/campaigns`), jsonBody(payload)) as Promise<GeoCampaign>;
}
export const createGeoCampaign = createCampaign;

export async function advanceCampaign(campaignId: number, payload?: CampaignAdvancePayload) {
  return fetcher(geoPath(`/campaigns/${campaignId}/advance`), jsonBody(payload || {})) as Promise<CampaignAdvanceResponse>;
}
export const advanceGeoCampaign = advanceCampaign;

export async function reconcileCampaign(campaignId: number) {
  return fetcher(geoPath(`/campaigns/${campaignId}/reconcile`), jsonBody()) as Promise<GeoCampaign>;
}
export const reconcileGeoCampaign = reconcileCampaign;

export function useContentPillars() {
  return useSWR<{ pillars: ContentPillar[] }>(geoPath('/content-pillars'), fetcher, { shouldRetryOnError: false });
}

export async function listContentPillars() {
  return fetcher(geoPath('/content-pillars')) as Promise<{ pillars: ContentPillar[] }>;
}

export async function reviewAdaptiveQuestion(questionId: number, payload: QuestionReviewPayload) {
  return fetcher(geoPath(`/questions/${questionId}/review`), jsonBody(payload)) as Promise<GeoWorkspaceRecord>;
}
