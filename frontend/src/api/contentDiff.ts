export type ArtifactDiffField =
  | 'title'
  | 'short_title'
  | 'hook'
  | 'body'
  | 'first_comment'
  | 'tags';

export type ArtifactDiffChangeType = 'added' | 'removed' | 'modified' | 'unchanged';

export type ArtifactDiffValue = string | string[] | null;

export type ArtifactVersionRef = {
  artifact_id: string;
  version: number;
  status: string;
  producer_stage?: string | null;
  producer_agent?: string | null;
  created_at?: string | null;
  content_hash: string;
  is_current: boolean;
};

export type ArtifactHistoryResponse = {
  schema_version: string;
  task_id: string;
  artifact_type: 'platform_copy';
  platform: string;
  code: 'OK' | 'ONLY_ONE_VERSION' | 'NO_CURRENT_VERSION' | string;
  versions: ArtifactVersionRef[];
  history_truncated: boolean;
  selection?: {
    base_version?: number | null;
    target_version?: number | null;
    relation?: string | null;
    lineage_confirmed?: boolean;
  } | null;
  comparison?: {
    rows?: unknown[];
    truncated?: boolean;
  } | null;
};

export type ContentDiffRow = {
  field: ArtifactDiffField;
  label: string;
  changeType: ArtifactDiffChangeType;
  before: ArtifactDiffValue;
  after: ArtifactDiffValue;
  beforeTruncated: boolean;
  afterTruncated: boolean;
};

const FIELD_LABELS: Record<ArtifactDiffField, string> = {
  title: '标题',
  short_title: '短标题',
  hook: '开篇钩子',
  body: '正文',
  first_comment: '首评',
  tags: '标签',
};

const CHANGE_TYPES = new Set<ArtifactDiffChangeType>([
  'added',
  'removed',
  'modified',
  'unchanged',
]);

function positiveInteger(value: number | undefined, name: string): number | undefined {
  if (value === undefined) return undefined;
  if (!Number.isInteger(value) || value < 1) throw new Error(`${name} 必须是正整数`);
  return value;
}

export function buildArtifactHistoryPath({
  taskId,
  artifactType,
  platform,
  limit = 20,
  baseVersion,
  targetVersion,
}: {
  taskId: string;
  artifactType: string;
  platform: string;
  limit?: number;
  baseVersion?: number;
  targetVersion?: number;
}): string {
  if (artifactType !== 'platform_copy') {
    throw new Error('首版修订对比仅支持 platform_copy');
  }
  if (!taskId.trim()) throw new Error('taskId 不能为空');
  if (!platform.trim()) throw new Error('platform 不能为空');
  if (!Number.isInteger(limit) || limit < 1 || limit > 50) {
    throw new Error('limit 必须在 1 到 50 之间');
  }

  const base = positiveInteger(baseVersion, 'baseVersion');
  const target = positiveInteger(targetVersion, 'targetVersion');
  const params = new URLSearchParams({ platform, limit: String(limit) });
  if (base !== undefined) params.set('base_version', String(base));
  if (target !== undefined) params.set('target_version', String(target));

  return `/api/tasks/${encodeURIComponent(taskId)}/artifacts/platform_copy/history?${params.toString()}`;
}

function normalizeValue(value: unknown): ArtifactDiffValue | undefined {
  if (value === null) return null;
  if (typeof value === 'string') return value;
  if (Array.isArray(value) && value.every((item) => typeof item === 'string')) {
    return value as string[];
  }
  return undefined;
}

export function normalizeContentDiffRows(rows: unknown): ContentDiffRow[] {
  if (!Array.isArray(rows)) return [];

  const normalized: ContentDiffRow[] = [];
  for (const raw of rows.slice(0, 32)) {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) continue;
    const row = raw as Record<string, unknown>;
    const field = row.field as ArtifactDiffField;
    const changeType = row.change_type as ArtifactDiffChangeType;
    if (!(field in FIELD_LABELS) || !CHANGE_TYPES.has(changeType)) continue;

    const before = normalizeValue(row.before);
    const after = normalizeValue(row.after);
    if (before === undefined || after === undefined) continue;

    normalized.push({
      field,
      label: FIELD_LABELS[field],
      changeType,
      before,
      after,
      beforeTruncated: row.before_truncated === true,
      afterTruncated: row.after_truncated === true,
    });
  }
  return normalized;
}
