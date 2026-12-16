import { labelStage } from '../../utils/labels.ts';

export type ToolTraceTone = 'neutral' | 'info' | 'success' | 'warning' | 'danger';

export type ToolTraceItem = {
  id: string;
  operationKey: string;
  stageId: string;
  stageLabel: string;
  actor: string;
  platform: string | null;
  scope: string | null;
  inputArtifactId: string | null;
  inputContentHash: string | null;
  displayStatus: string;
  statusLabel: string;
  tone: ToolTraceTone;
  timestamp: string;
  errorCode: string | null;
  errorMessage: string | null;
};

function asRecord(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown>
    : null;
}

function asText(value: unknown): string {
  return typeof value === 'string' ? value.trim() : '';
}

function statusPresentation(
  status: string,
  hasError: boolean,
  isStale: boolean,
): Pick<ToolTraceItem, 'displayStatus' | 'statusLabel' | 'tone'> {
  if (status === 'executing' && isStale) {
    return {
      displayStatus: 'stale_executing',
      statusLabel: '执行超时，需人工核对',
      tone: 'warning',
    };
  }
  if (status === 'prepared' && hasError) {
    return { displayStatus: 'preflight_stopped', statusLabel: '执行前停手', tone: 'warning' };
  }
  if (status === 'executing' && hasError) {
    return { displayStatus: 'in_doubt', statusLabel: '结果待核验', tone: 'warning' };
  }

  const statuses: Record<string, Pick<ToolTraceItem, 'displayStatus' | 'statusLabel' | 'tone'>> = {
    prepared: { displayStatus: 'prepared', statusLabel: '等待执行', tone: 'neutral' },
    executing: { displayStatus: 'executing', statusLabel: '执行中', tone: 'info' },
    applied: { displayStatus: 'applied', statusLabel: '已应用，尚未核验', tone: 'info' },
    reconciled: { displayStatus: 'reconciled', statusLabel: '已核验', tone: 'success' },
    blocked: { displayStatus: 'blocked', statusLabel: '已阻断', tone: 'danger' },
  };
  return statuses[status] ?? {
    displayStatus: 'unknown',
    statusLabel: '状态未知',
    tone: 'neutral',
  };
}

export function buildToolTraceItems(operations: unknown[]): ToolTraceItem[] {
  return operations.flatMap((value) => {
    const operation = asRecord(value);
    if (!operation) return [];

    const id = asText(operation.operation_id);
    const stageId = asText(operation.stage_id);
    if (!id || !stageId) return [];

    const errorCode = asText(operation.error_code) || null;
    const errorMessage = asText(operation.error_message) || null;
    const presentation = statusPresentation(
      asText(operation.status),
      Boolean(errorCode || errorMessage),
      operation.stale === true || asText(operation.freshness) === 'stale',
    );

    return [{
      id,
      operationKey: asText(operation.operation_key),
      stageId,
      stageLabel: labelStage(stageId),
      actor: asText(operation.actor) || '未知执行方',
      platform: asText(operation.platform) || null,
      scope: asText(operation.scope) || null,
      inputArtifactId: asText(operation.input_artifact_id) || null,
      inputContentHash: asText(operation.input_content_hash) || null,
      ...presentation,
      timestamp: asText(operation.updated_at) || asText(operation.created_at),
      errorCode,
      errorMessage,
    }];
  }).sort((left, right) => {
    const leftTime = Date.parse(left.timestamp);
    const rightTime = Date.parse(right.timestamp);
    return (Number.isNaN(rightTime) ? 0 : rightTime) - (Number.isNaN(leftTime) ? 0 : leftTime);
  });
}

export type ToolTraceSummary = {
  total: number;
  active: number;
  needsAttention: number;
  applied: number;
  verified: number;
};

export function summarizeToolTrace(items: Array<Pick<ToolTraceItem, 'displayStatus'>>): ToolTraceSummary {
  return items.reduce<ToolTraceSummary>((summary, item) => {
    summary.total += 1;
    if (item.displayStatus === 'executing') summary.active += 1;
    if (['stale_executing', 'preflight_stopped', 'in_doubt', 'blocked'].includes(item.displayStatus)) {
      summary.needsAttention += 1;
    }
    if (item.displayStatus === 'applied') summary.applied += 1;
    if (item.displayStatus === 'reconciled') summary.verified += 1;
    return summary;
  }, { total: 0, active: 0, needsAttention: 0, applied: 0, verified: 0 });
}
