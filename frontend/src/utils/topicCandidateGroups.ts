/**
 * 选题候选组定义 —— 唯一真源
 *
 * 这里是全项目唯一维护别名列表的地方。
 * taskState.ts 和 TopicResultPanel.tsx 都从这里导入，不再各自维护。
 *
 * 新增后端别名时，只需在对应组的 sourceKeys 里追加一项即可。
 */

export type CandidateGroupDef = {
  /** 规范化 key，用于提交选题时的 candidate_group 字段 */
  key: string;
  /** 后端可能输出的所有别名，按优先级排列 */
  sourceKeys: readonly string[];
  /** 界面展示名称 */
  label: string;
};

export const CANDIDATE_GROUPS: readonly CandidateGroupDef[] = [
  {
    key: 'long_form_candidates',
    sourceKeys: [
      'long_form_candidates',
      'long_form_topic_candidates',
      'longform_topic_candidates',
      'longform_candidates',
      'long_article_candidates',
      'long_article_topic_candidates',
      'topic_candidates',
    ],
    label: '长文选题',
  },
  {
    key: 'micro_headline_candidates',
    sourceKeys: [
      'micro_headline_candidates',
      'micro_article_candidates',
      'micro_article_topic_candidates',
      'micro_post_topic_candidates',
      'microheadline_topic_candidates',
      'microheadline_candidates',
      'microblog_candidates',
      'weitoutiao_candidates',
      'weitoutiao_topic_candidates',
      'weituotiao_candidates',
      'weituotiao_topic_candidates',
      'micro_headline_topic_candidates',
      'micro_post_candidates',
      'short_article_candidates',
    ],
    label: '微头条选题',
  },
] as const;

/** 所有别名的扁平列表，供 hasTopicCandidates 使用 */
export const ALL_CANDIDATE_KEYS: readonly string[] = CANDIDATE_GROUPS.flatMap(
  (g) => g.sourceKeys,
);

const CANDIDATE_ID_FIELDS = ['id', 'candidate_id', 'topic_id', 'code'] as const;

/** 统一从候选记录提取非空有效 ID，兼容 id / candidate_id / topic_id / code */
export function extractCandidateId(candidate: unknown): string | null {
  if (!candidate || typeof candidate !== 'object' || Array.isArray(candidate)) return null;
  const record = candidate as Record<string, unknown>;
  for (const field of CANDIDATE_ID_FIELDS) {
    const raw = record[field];
    if (raw === null || raw === undefined) continue;
    if (typeof raw === 'string') {
      const trimmed = raw.trim();
      if (trimmed.length > 0) return trimmed;
    } else if (typeof raw === 'number') {
      if (Number.isFinite(raw)) {
        const str = String(raw).trim();
        if (str.length > 0) return str;
      }
    }
  }
  return null;
}
