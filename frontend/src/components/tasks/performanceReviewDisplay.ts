import { platformLabels } from '../../utils/formatters';

export type ReviewRecord = Record<string, unknown>;
export const asReviewRecord = (value: unknown): ReviewRecord | null =>
  value && typeof value === 'object' && !Array.isArray(value) ? value as ReviewRecord : null;
const records = (value: unknown) => Array.isArray(value)
  ? value.map(asReviewRecord).filter((item): item is ReviewRecord => item !== null) : [];
const nonnegative = (value: unknown): number | null =>
  typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : null;
const count = (value: unknown) => {
  const number = nonnegative(value);
  return number !== null && Number.isInteger(number) ? number : null;
};
export const displayCount = (value: unknown) => count(value)?.toString() ?? '未知';
const rounded = (value: number) => String(Number(value.toFixed(2)));

export const reviewMetricLabels = [
  ['exposure', '曝光'], ['reads', '阅读/播放'], ['likes', '点赞'],
  ['comments', '评论'], ['shares', '分享'], ['collects', '收藏'],
  ['fans_gain', '涨粉'], ['finish_rate', '完播率'], ['click_rate', '点击率'], ['revenue', '收益'],
] as const;

export function displayMetric(field: string, value: unknown): string {
  const number = nonnegative(value);
  if (number === null) return '未知';
  if (field === 'finish_rate' || field === 'click_rate') return number <= 1 ? `${rounded(number * 100)}%` : '未知';
  return String(number);
}

export function displayHours(value: unknown): string {
  const hours = nonnegative(value);
  return hours === null ? '未知' : hours < 1 ? `${rounded(hours * 60)} 分钟` : `${rounded(hours)} 小时`;
}

export function displayReviewDate(value: unknown): string {
  if (typeof value !== 'string' || !/(?:Z|[+-]\d{2}:\d{2})$/i.test(value)) return '未知';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? '未知' : new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
  }).format(date);
}

const platformKey = (work: ReviewRecord) => {
  const platform = typeof work.platform === 'string' ? work.platform : '';
  if (platform === 'toutiao') return work.content_type === '微头条' ? 'toutiao_micro' : 'toutiao_long';
  return platform;
};
export const displayReviewPlatform = (value: unknown) => typeof value === 'string'
  ? platformLabels[value] || (value === 'toutiao' ? '头条号' : value) : '未知平台';
const hasIdentity = (work: ReviewRecord) => typeof work.platform === 'string'
  && typeof work.work_id === 'string' && work.work_id.trim().length > 0;
const sameWork = (left: ReviewRecord, right: ReviewRecord) => hasIdentity(left) && hasIdentity(right)
  && left.work_id === right.work_id
  && String(left.platform).replace(/^toutiao_(long|micro)$/, 'toutiao')
    === String(right.platform).replace(/^toutiao_(long|micro)$/, 'toutiao');

function workTimeFact(work: ReviewRecord, timeFacts: ReviewRecord[], role: string, refsKey: string) {
  const refs = asReviewRecord(work.time_refs)?.[refsKey];
  const candidates = timeFacts.filter((fact) => fact.role === role && sameWork(work, fact));
  return candidates.find((fact) => Array.isArray(refs) && refs.includes(fact.fact_id))
    || (candidates.length === 1 ? candidates[0] : null);
}

function timeHours(fact: ReviewRecord | null, fallback: unknown) {
  if (!fact) return fallback;
  return ['unknown', 'unavailable', 'conflicting'].includes(String(fact.status)) ? null : fact.elapsed_hours;
}

export function reviewText(value: unknown, keys: string[] = []): string {
  if (typeof value === 'string') return value;
  const record = asReviewRecord(value);
  if (!record) return '';
  return keys.map((key) => record[key]).filter((item): item is string => typeof item === 'string').join(' · ');
}

export function getReviewDisplay(content: ReviewRecord) {
  const basis = asReviewRecord(content.observation_basis) || {};
  const manual = content.input_provenance === 'explicit_manual_metrics'
    || basis.input_provenance === 'explicit_manual_metrics';
  const confirmation = asReviewRecord(basis.publication_confirmation) || {};
  const covered = Array.isArray(confirmation.covered_platforms) ? confirmation.covered_platforms : [];
  const timeFacts = records(content.time_facts);
  const factRows = records(content.observed_facts);
  const works = factRows.map((work) => {
    const sourceMetrics = asReviewRecord(work.metrics) || work;
    const metrics = Object.fromEntries(reviewMetricLabels.map(([field]) => [field,
      field === 'reads' && !('reads' in sourceMetrics) ? sourceMetrics.reads_cumulative : sourceMetrics[field],
    ]));
    const capture = workTimeFact(work, timeFacts, 'work_capture_span', 'observation_windows');
    const age = workTimeFact(work, timeFacts, 'work_publish_age_at_latest_capture', 'publication_ages');
    const adjacent = workTimeFact(work, timeFacts, 'latest_adjacent_interval', 'adjacent_intervals');
    const confirmed = work.publication_confirmed === true || (confirmation.confirmed === true
      && work.status !== 'publication_unconfirmed' && hasIdentity(work) && covered.includes(platformKey(work)));
    return {
      manual: manual || work.input_provenance === 'explicit_manual_metrics',
      identity: hasIdentity(work),
      platform: displayReviewPlatform(platformKey(work)),
      workId: typeof work.work_id === 'string' && work.work_id.trim() ? work.work_id : '作品身份未知',
      contentType: typeof work.content_type === 'string' ? work.content_type : '',
      confirmed,
      explicitlyUnconfirmed: work.publication_confirmed === false || work.status === 'publication_unconfirmed',
      observed: hasIdentity(work) && reviewMetricLabels.some(([field]) => nonnegative(metrics[field]) !== null),
      metrics,
      capture,
      captureHours: timeHours(capture, work.observation_window_elapsed_hours),
      ageHours: timeHours(age, work.age_hours),
      adjacentHours: timeHours(adjacent, undefined),
      observationCount: count(work.observation_count) ?? count(capture?.snapshot_count),
      note: typeof work.note === 'string' ? work.note : '',
    };
  });
  const uniqueWorks = new Map(works.filter((work) => work.identity)
    .map((work) => [`${work.platform}:${work.workId}`, work]));
  const knownConfirmed = [...uniqueWorks.values()].filter((work) => work.confirmed).length;
  const knownObserved = [...uniqueWorks.values()].filter((work) => work.observed).length;
  const globalWindow = asReviewRecord(basis.global_capture_envelope) || asReviewRecord(basis.observation_window);
  const unconfirmed = Array.isArray(basis.unconfirmed_target_platforms)
    ? basis.unconfirmed_target_platforms.filter((item): item is string => typeof item === 'string') : [];
  const findings = asReviewRecord(content.findings) || {};
  const legacyInsights = Array.isArray(content.insights) ? content.insights
    : Array.isArray(findings.observed_facts) ? findings.observed_facts
    : Array.isArray(findings.inferred_observations) ? findings.inferred_observations : [];
  const recommendations = Array.isArray(content.recommendations) ? content.recommendations
    : Array.isArray(content.recommendations_for_next_tasks) ? content.recommendations_for_next_tasks
    : Array.isArray(content.recommendations_for_follow_up_tasks) ? content.recommendations_for_follow_up_tasks : [];
  return {
    manual,
    hasTimeContract: typeof content.adapter_version === 'string' && content.adapter_version.length > 0
      && asReviewRecord(content.time_fact_catalog) !== null && Array.isArray(content.time_facts),
    works,
    confirmedCount: count(basis.confirmed_work_count) ?? (knownConfirmed > 0 ? knownConfirmed : null),
    observedCount: count(basis.observed_work_count) ?? (uniqueWorks.size ? knownObserved : null),
    unobservedCount: count(basis.unobserved_confirmed_work_count)
      ?? (knownConfirmed > 0 ? [...uniqueWorks.values()].filter((work) => work.confirmed && !work.observed).length : null),
    observationCount: count(basis.real_observation_count) ?? count(globalWindow?.observation_count),
    globalWindow,
    unconfirmed,
    insights: legacyInsights.map((item) => reviewText(item, ['statement', 'observation', 'text'])).filter(Boolean),
    inferences: records(content.inferences),
    recommendations: recommendations.map((item) => reviewText(item, ['action', 'reason', 'rationale'])).filter(Boolean),
    limitations: Array.isArray(content.limitations) ? content.limitations.filter((item): item is string => typeof item === 'string') : [],
  };
}
