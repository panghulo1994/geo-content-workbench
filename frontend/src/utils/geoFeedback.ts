const object = (v: unknown): Record<string, unknown> => v && typeof v === 'object' && !Array.isArray(v) ? v as Record<string, unknown> : {};
const strings = (v: unknown): string[] => Array.isArray(v) ? v.filter((s): s is string => typeof s === 'string') : [];
const summaryText = (value: unknown, limit = 500): string | undefined =>
  typeof value === 'string' && value.length > 0 && value.length <= limit && !/[\x00-\x08\x0b-\x1f]/.test(value) ? value : undefined;
const summaries = (value: unknown): string[] => strings(value).filter(v => summaryText(v) !== undefined).slice(0, 8);
const positiveId = (value: unknown): value is number => typeof value === 'number' && Number.isSafeInteger(value) && value > 0;
const referenceId = (value: unknown): value is string => typeof value === 'string' && /^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$/.test(value);

function taskStrategy(raw: unknown): Record<string, string | string[]> {
  const value = object(raw);
  const result: Record<string, string | string[]> = {};
  for (const key of ['suggested_title', 'topic_title', 'brand_expression']) {
    const text = summaryText(value[key], 200);
    if (text) result[key] = text;
  }
  for (const key of ['change_actions', 'verification_plan', 'recommended_structure', 'must_contain_keywords']) {
    if (Array.isArray(value[key])) result[key] = summaries(value[key]);
  }
  return result;
}

function fitTaskLineage<T extends Record<string, unknown>>(value: T): T {
  const byteSize = (item: unknown) => new TextEncoder().encode(JSON.stringify(item)).length;
  const lists = [...Object.values(object(value.strategy)), value.content_gaps,
    value.source_references, value.evidence_refs, object(value.round_comparison).rounds]
    .filter((item): item is unknown[] => Array.isArray(item));
  // Individual limits also need a combined UTF-8 budget, especially for Chinese
  // analysis and long source URLs. Drop surplus entries, never clip raw text.
  while (byteSize(value) > 24000) {
    const largest = lists.filter(item => item.length).sort((a, b) => byteSize(b) - byteSize(a))[0];
    if (!largest) break;
    largest.pop();
  }
  return value;
}

type SourceReference = {source_id: number; url: string; claim_id?: string; paragraph_number?: number};
function taskReferences(raw: unknown, relations: unknown = []) {
  const boundary = geoSemanticBoundary(raw);
  const claims = Array.isArray(boundary.source_claims) ? boundary.source_claims.map(object).slice(0, 50) : [];
  const refs: SourceReference[] = [];
  const evidenceRefs = (Array.isArray(relations) ? relations : []).filter(positiveId).slice(0, 50).map(id => `source:${id}`);
  for (const claim of claims) {
    if (!positiveId(claim.source_id)) continue;
    const claimId = referenceId(claim.claim_id) ? claim.claim_id : undefined;
    const paragraph = positiveId(claim.paragraph_number) ? claim.paragraph_number : undefined;
    const claimRef = claimId ? `claim:${claimId}:source:${claim.source_id}${paragraph ? `:paragraph:${paragraph}` : ''}` : `source:${claim.source_id}`;
    evidenceRefs.push(referenceId(claimRef) ? claimRef : `source:${claim.source_id}`);
    if (typeof claim.source_url !== 'string' || claim.source_url.length > 2048 || /[\x00-\x20]/.test(claim.source_url)) continue;
    try {
      const url = new URL(claim.source_url);
      if (!['https:', 'http:'].includes(url.protocol) || url.username || url.password) continue;
      refs.push({source_id: claim.source_id, url: claim.source_url,
        ...(claimId ? {claim_id: claimId} : {}), ...(paragraph ? {paragraph_number: paragraph} : {})});
    } catch { /* Invalid references remain visible in review, never in task inputs. */ }
  }
  return {evidence_refs: Array.from(new Set(evidenceRefs)).slice(0, 50), source_references: refs};
}

function taskSemanticText(raw: unknown, refs: SourceReference[]): string {
  if (!canAdoptGeoSemantic(raw)) return '来源声明核验契约无效，禁止采用。';
  const boundary = geoSemanticBoundary(raw);
  const questions = Array.isArray(boundary.verification_questions) ? boundary.verification_questions.map(object).slice(0, 8) : [];
  return ['第三方来源与待核实边界：来源原句留在信源库，以下引用不代表事实已核实。',
    ...refs.map(ref => `${ref.claim_id ? `[${ref.claim_id}] ` : ''}来源 #${ref.source_id}${ref.paragraph_number ? ` 段落 ${ref.paragraph_number}` : ''}：${ref.url}`),
    ...questions.map(q => summaryText(q.question)).filter((q): q is string => !!q).map(q => `待核实问题：${q}`),
  ].join('\n');
}

export type GeoTopicSuggestion = ReturnType<typeof buildGeoFeedback>;

export function selectGeoTopicSuggestions(records: unknown[], projectId: number | null, limit = 5): GeoTopicSuggestion[] {
  if (!projectId) return [];
  const seen = new Set<string>();
  return records.map(object).filter(record => {
    const meta = object(record.metadata);
    const title = object(meta.optimization_strategy).suggested_title;
    return record.project_id === projectId && record.kind === 'attribution' && record.status === 'ready' &&
      record.execution_mode === 'real' && meta.analysis_mode === 'real_llm' && canAdoptGeoSemantic(meta) &&
      Number.isInteger(record.id) && Number(record.id) > 0 &&
      Number.isInteger(meta.diagnostic_record_id) && Number(meta.diagnostic_record_id) > 0 &&
      typeof title === 'string' && Boolean(title.trim());
  }).sort((a, b) => Number(b.id) - Number(a.id)).filter(record => {
    const title = String(object(object(record.metadata).optimization_strategy).suggested_title).trim();
    if (seen.has(title)) return false;
    seen.add(title);
    return true;
  }).slice(0, limit).map(record => {
    const meta = object(record.metadata);
    return buildGeoFeedback({id: Number(meta.diagnostic_record_id), project_id: projectId, relations: meta.source_relations}, normalizeGeoAttribution(record));
  });
}

export function geoTopicTaskInput(selected: GeoTopicSuggestion | null, focus: string, initialFeedback?: Record<string, unknown>) {
  return {
    focus: [selected?.focus, focus.trim()].filter(Boolean).join('\n\n'),
    title: selected?.title || '',
    feedback: selected?.lineage ?? initialFeedback,
  };
}

export function normalizeGeoAttribution(raw: unknown) {
  const record = object(raw);
  const meta = object(record.metadata);
  const strategy = object(meta.optimization_strategy);
  return {
    ...meta,
    record_id: Number(record.id),
    attribution_status: meta.analysis_mode === 'real_llm' && record.status === 'ready' && canAdoptGeoSemantic(meta) ? 'ready' : 'failed',
    attribution_summary: String(meta.model_bias_summary || ''),
    missing_features: strings(meta.content_gaps),
    recommended_optimizations: strings(strategy.change_actions).length ? strings(strategy.change_actions) : strings(strategy.key_arguments),
    strategy,
  };
}

export function buildGeoFeedback(selected: {id: number; project_id: number; relations?: unknown}, attribution: {record_id: number; [key: string]: unknown}) {
  const s = taskStrategy(attribution.strategy);
  const evidence = object(attribution.evidence_scope);
  const comparison = object(attribution.round_comparison);
  const rounds = (Array.isArray(comparison.rounds) ? comparison.rounds.map(object) : []).filter(r => positiveId(r.record_id)).slice(0, 50).map(r => ({record_id:r.record_id as number,
    ...(typeof r.source_count === 'number' && Number.isSafeInteger(r.source_count) && r.source_count >= 0 ? {source_count:r.source_count} : {}),
    ...(typeof r.brand_mentioned === 'boolean' || r.brand_mentioned === null ? {brand_mentioned:r.brand_mentioned} : {})}));
  const sampleCount = typeof comparison.sample_count === 'number' && Number.isSafeInteger(comparison.sample_count) && comparison.sample_count >= 0 ? comparison.sample_count : 0;
  const references = taskReferences(attribution, selected.relations);
  const lineage = fitTaskLineage({source_type:'attribution',evidence_scope:{source_type:'attribution',original_content_read:evidence.original_content_read === true,policy_facts_verified:false},
    round_comparison:{sample_count:sampleCount,rounds},project_id:selected.project_id, diagnostic_record_id:selected.id, attribution_record_id:attribution.record_id,
    ...references,strategy:s,content_gaps:summaries(attribution.missing_features)});
  const sections: [string, unknown][] = [
    ['必含关键词', s.must_contain_keywords], ['建议大纲', s.recommended_structure],
    ['待补证据', lineage.content_gaps], ['具体修改', s.change_actions],
    ['下轮验证', s.verification_plan],
  ];
  const title = String(s.suggested_title || 'GEO 下一轮内容优化');
  const evidenceText = `\n原文核验范围：${evidence.original_content_read === true ? "已读取关联内容快照（不等于公开作品核验）" : "未取得关联原文，不能断言内容缺失"}\n跨轮对照：${sampleCount} 个可比样本\n${rounds.map(r => `#${r.record_id}：来源 ${r.source_count ?? '未知'} 条；品牌提及 ${r.brand_mentioned === true ? "是" : r.brand_mentioned === false ? "否" : "未知"}`).join("\n")}\n对照结果不证明因果。`;
  const focus = `【GEO 下一轮建议】\n${title}\n项目 #${selected.project_id} / 诊断 #${selected.id} / 归因 #${attribution.record_id}\n` +
    sections.map(([label, values]) => `${label}：\n${strings(values).join('\n') || '资料不足，待补充'}`).join('\n') +
    `\n品牌表达：${String(s.brand_expression || '仅采用已核验的品牌事实')}\n建议为待验证假设；未引用不等于未收录，不虚构事实、案例或采纳原因。`;
  return {title, focus:focus + evidenceText + "\n" + taskSemanticText(attribution, references.source_references), lineage};
}

// Legacy records stay readable; these checks never regenerate stored proposals.
export function geoSemanticBoundary(raw: unknown): Record<string, unknown> {
  const value = object(raw);
  const scope = object(value.evidence_scope);
  return Object.keys(object(scope.citation_body_semantics)).length ? object(scope.citation_body_semantics) : value;
}

function geoSemanticReviews(raw: unknown): Record<string, unknown>[] {
  const value = object(raw);
  const nested = object(object(value.evidence_scope).citation_body_semantics);
  return [value, nested].filter(item => Object.prototype.hasOwnProperty.call(item, 'semantic_review'))
    .map(item => object(item.semantic_review));
}

export function canAdoptGeoSemantic(raw: unknown): boolean {
  return geoSemanticReviews(raw).every(review =>
    review.status === 'contract_valid_pending_review' || review.status === 'no_body_pending_review');
}

export function geoSemanticText(raw: unknown): string {
  const boundary = geoSemanticBoundary(raw);
  const reviews = geoSemanticReviews(raw);
  if (reviews.some(item => item.status === 'failed')) return '来源声明约束检查未通过，禁止采用；请先修复并重新验收。';
  if (!canAdoptGeoSemantic(raw)) return '来源声明核验契约未知或无效，禁止采用；请先核查记录格式与核验状态。';
  if (!reviews.length) return '旧建议未记录结构化核验信息；来源说法仍待核实，不代表事实已核准。';
  const claims = Array.isArray(boundary.source_claims) ? boundary.source_claims.map(object) : [];
  const questions = Array.isArray(boundary.verification_questions) ? boundary.verification_questions.map(object) : [];
  return ['第三方来源与待核实边界：仅核对声明及引用结构，不代表语义验收或官方事实核验通过。',
    ...claims.map(c => `[${String(c.claim_id || '')}] 第三方声称（待核实）：${String(c.quote || '')}\n来源：${String(c.source_title || '')} ${String(c.source_url || '')}；来源 #${String(c.source_id || '')} 段落 ${String(c.paragraph_number || '')}`),
    '待核实问题：', ...questions.map(q => `[${strings(q.claim_ids).join('、')}] ${String(q.question || '')}`),
  ].join('\n');
}

export function buildCitationProposalFeedback(selected: {id: number; project_id: number}, proposal: { [key: string]: unknown }) {
  if (!canAdoptGeoSemantic(proposal)) return null;
  const strategy = taskStrategy(proposal);
  const references = taskReferences(proposal);
  const contentGaps = summaries(proposal.content_gaps);
  const lineage = fitTaskLineage({source_type:'citation',project_id: selected.project_id, diagnostic_record_id: selected.id,
    strategy,content_gaps:contentGaps,...references,evidence_scope:{source_type:'citation',original_content_read:false,policy_facts_verified:false}});
  return {
    title: String(strategy.topic_title || '截流选题（来自信源逆向情报）'),
    focus: `【信源逆向情报截流选题】\n必含关键词：${strings(strategy.must_contain_keywords).join('、') || '（无）'}\n建议大纲：\n${strings(strategy.recommended_structure).join('\n') || '（无）'}\n待核实内容差异：${contentGaps.join('；') || '（无）'}\n${taskSemanticText(proposal, references.source_references)}`,
    lineage,
  };
}
