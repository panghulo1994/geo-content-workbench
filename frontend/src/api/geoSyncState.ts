import type { GeoSyncEvent, GeoSyncStatus, GeoTaskBinding } from './types';

const GEO_SYNC_MESSAGE_ID_PREFIX = 'geo-content';

export type GeoSyncNextAction =
  | 'select_task'
  | 'select_project'
  | 'loading'
  | 'bind'
  | 'binding_mismatch'
  | 'enqueue'
  | 'dispatch'
  | 'wait'
  | 'requeue'
  | 'failed'
  | 'complete';

type GeoSyncDecisionInput = {
  hasTask: boolean;
  selectedProjectId: number | null;
  syncLoaded?: boolean;
  bindingProjectId?: number | null;
  latestStatus?: GeoSyncStatus | null;
  nextAttemptAt?: string | null;
  now?: Date;
};

export type GeoSyncActionTarget = Pick<
  GeoSyncEvent,
  'message_id' | 'source_revision'
>;

type GeoSyncEventCandidate = GeoSyncActionTarget & Pick<
  GeoSyncEvent,
  'status' | 'created_at' | 'next_attempt_at'
>;

type GeoSyncDispatchContext = Pick<
  GeoSyncDecisionInput,
  'hasTask' | 'selectedProjectId' | 'syncLoaded' | 'bindingProjectId' | 'now'
>;

const STATUS_LABELS: Record<GeoSyncStatus, string> = {
  pending: '待投递',
  sending: '发送中',
  retry_wait: '等待重试',
  delivered: '已送达',
  in_doubt: '结果未知',
  dead: '投递终止',
};

export function geoSyncStatusLabel(status: string): string {
  return STATUS_LABELS[status as GeoSyncStatus] ?? `未知状态（${status}）`;
}

export function canRequeueGeoSync(status: string): boolean {
  return status === 'in_doubt';
}

export function orderGeoSyncEvents<T extends GeoSyncEventCandidate>(
  events: readonly T[],
): T[] {
  return [...events].sort((left, right) => (
    right.created_at.localeCompare(left.created_at)
    || right.source_revision - left.source_revision
    || right.message_id.localeCompare(left.message_id)
  ));
}

function retryIsDue(nextAttemptAt: string | null | undefined, now: Date): boolean {
  if (!nextAttemptAt) return false;
  const dueAt = Date.parse(nextAttemptAt);
  return Number.isFinite(dueAt) && dueAt <= now.getTime();
}

export function nextGeoSyncAction({
  hasTask,
  selectedProjectId,
  syncLoaded = true,
  bindingProjectId,
  latestStatus,
  nextAttemptAt,
  now = new Date(),
}: GeoSyncDecisionInput): GeoSyncNextAction {
  if (!hasTask) return 'select_task';
  if (!selectedProjectId) return 'select_project';
  if (!syncLoaded) return 'loading';
  if (!bindingProjectId) return 'bind';
  if (bindingProjectId !== selectedProjectId) return 'binding_mismatch';
  if (!latestStatus) return 'enqueue';
  if (latestStatus === 'pending') return 'dispatch';
  if (latestStatus === 'retry_wait') {
    return retryIsDue(nextAttemptAt, now) ? 'dispatch' : 'wait';
  }
  if (latestStatus === 'sending') return 'wait';
  if (latestStatus === 'in_doubt') return 'requeue';
  if (latestStatus === 'dead') return 'failed';
  return 'complete';
}

export function selectLatestDispatchableGeoSyncEvent<T extends GeoSyncEventCandidate>(
  events: readonly T[],
  context: GeoSyncDispatchContext,
): T | null {
  const latestEvent = orderGeoSyncEvents(events)[0];
  if (!latestEvent) return null;
  const action = nextGeoSyncAction({
    ...context,
    latestStatus: latestEvent.status,
    nextAttemptAt: latestEvent.next_attempt_at,
  });
  return action === 'dispatch' ? latestEvent : null;
}

export function findEarliestBlockingGeoSyncEvent<T extends GeoSyncEventCandidate>(
  events: readonly T[],
  targetRevision: number | null | undefined,
): T | null {
  if (typeof targetRevision !== 'number') return null;
  const unresolved = events.filter(
    (item) => item.source_revision < targetRevision && item.status !== 'delivered' && item.status !== 'dead',
  );
  if (unresolved.length === 0) return null;
  return [...unresolved].sort((left, right) => (
    left.source_revision - right.source_revision
    || left.created_at.localeCompare(right.created_at)
    || left.message_id.localeCompare(right.message_id)
  ))[0];
}

export function buildGeoSyncActionTarget(
  taskId: string | null | undefined,
  revision: number | null | undefined,
): GeoSyncActionTarget | null {
  if (!taskId || typeof revision !== 'number' || !Number.isInteger(revision) || revision < 1) {
    return null;
  }
  return {
    message_id: `${GEO_SYNC_MESSAGE_ID_PREFIX}:${taskId}:r${revision}`,
    source_revision: revision,
  };
}

function geoSyncTargetText(target: GeoSyncActionTarget): string {
  return `message_id：${target.message_id}\nrevision ${target.source_revision}`;
}

export function geoSyncDeadGuidance(target: GeoSyncActionTarget | null): string {
  return [
    '最新事件已终止投递（dead）。同一 revision 恢复仅适用于当前 payload 已修复且发生变化，并由你明确授权复用同一 message_id 的情况。',
    'payload 未变化只会幂等返回原 dead 事件；不满足恢复前提时，请提升 revision 后重新入队。',
    target ? geoSyncTargetText(target) : '',
  ].filter(Boolean).join('\n');
}

export function geoSyncEnqueueConfirmation(
  target: GeoSyncActionTarget,
  recoveringDeadSameRevision: boolean,
): string {
  if (recoveringDeadSameRevision) {
    return `${geoSyncDeadGuidance(target)}\n确认已满足上述前提，并明确授权按此目标请求恢复为 pending 吗？`;
  }
  return `即将把当前任务修订写入 GEO outbox：\n${geoSyncTargetText(target)}\n确认继续吗？`;
}

export function geoSyncDispatchConfirmation(target: GeoSyncActionTarget): string {
  return `即将定向投递以下最新事件：\n${geoSyncTargetText(target)}\n请核对目标后确认继续。`;
}

// 回流状态还没读回来时，"未绑定 / 事件数 0" 是编造的结论：面板必须说"读取中"，
// 不能让人据此重复双端绑定或以为入队没落库。
export function geoSyncBindingSummary(
  syncLoaded: boolean,
  binding: Pick<GeoTaskBinding, 'status' | 'project_id'> | null | undefined,
): string {
  if (!syncLoaded) return '读取中';
  if (!binding) return '未绑定';
  return `${binding.status} / 项目 #${binding.project_id}`;
}

export function geoSyncEventCountLabel(
  syncLoaded: boolean,
  count: number | null | undefined,
): string {
  if (!syncLoaded || typeof count !== 'number') return '读取中';
  return String(count);
}
