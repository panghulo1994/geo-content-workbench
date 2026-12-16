import type { TaskView } from '../api/types';

export type TaskQualityState = {
  kind: 'unchecked' | 'failed' | 'stale' | 'passed';
  label: string;
  detail: string;
  stageId?: string;
  reportId?: string;
};

const record = (value: unknown): Record<string, unknown> | null =>
  value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : null;
const text = (value: unknown): string => typeof value === 'string' ? value.trim() : '';

/** A stage verdict is not a policy compliance percentage or approval to publish. */
export function selectTaskQuality(taskView: TaskView): TaskQualityState {
  const unchecked = (detail: string): TaskQualityState => ({ kind: 'unchecked', label: '未检查', detail });
  const task = taskView.task;
  if (!task) return unchecked('暂无任务质检记录');

  const artifacts = taskView.active_artifacts || [];
  const reports = artifacts.filter((item) => item.artifact_type === 'supervision_report');
  const activeReport = reports[reports.length - 1];
  const report = record(taskView.supervision?.current) || record(activeReport);
  if (!report) return unchecked('尚无阶段质检报告');
  const content = record(report.content);
  if (!content) return unchecked('质检报告内容不可用');

  const stageId = text(content.stage_id) || text(report.producer_stage);
  const reportId = text(report.artifact_id);
  const stale = (detail: string): TaskQualityState => ({ kind: 'stale', label: '已过期', detail, stageId, reportId });
  if (text(report.task_id) && report.task_id !== task.task_id) return stale('报告属于其他任务');
  if (text(report.status) && !['active', 'published_locked'].includes(text(report.status))) return stale('报告已不是当前有效产物');
  if (activeReport && reportId && activeReport.artifact_id !== reportId) return stale('报告已被新版本替换');
  if (typeof content.task_execution_epoch === 'number' && content.task_execution_epoch !== task.execution_epoch) {
    return stale('报告属于上一执行轮次，等待重新检查');
  }

  // Task revision changes on ordinary state updates; the producer binds reports to epochs and artifact IDs instead.
  if (report.task_id !== task.task_id || !reportId || !stageId
    || !Number.isInteger(content.task_execution_epoch) || Number(content.task_execution_epoch) < 1
    || !Number.isInteger(content.execution_epoch) || Number(content.execution_epoch) < 1) {
    return unchecked('报告缺少任务或轮次身份，无法确认当前质检结果');
  }
  const evaluatedIds = content.evaluated_artifact_ids;
  if (!Array.isArray(evaluatedIds) || evaluatedIds.length === 0 || evaluatedIds.some((id) => !text(id))) {
    return unchecked('报告缺少受检产物身份，等待重新检查');
  }
  if (evaluatedIds.some((id) => !artifacts.some((artifact) => {
    const stored = record(artifact);
    return artifact.artifact_id === id
      && (!text(stored?.task_id) || stored?.task_id === task.task_id)
      && (!text(stored?.status) || ['active', 'published_locked'].includes(text(stored?.status)));
  }))) return stale('受检产物已更新或不再有效，等待重新检查');

  const newerStageRun = (taskView.stage_runs || []).some((run) => run.stage_id === stageId
    && run.task_execution_epoch === task.execution_epoch
    && typeof run.execution_epoch === 'number' && typeof content.execution_epoch === 'number'
    && run.execution_epoch > content.execution_epoch);
  if (newerStageRun) return stale('该阶段已有更新执行，等待本次质检结果');

  const outcome = text(content.outcome) || text(content.status);
  if (text(content.outcome) && text(content.status) && content.outcome !== content.status) {
    return unchecked('报告结论不一致，无法确认质检结果');
  }
  const detail = text(content.message) || text(content.summary) || '仅代表该阶段受检产物，不等于发布批准';
  if (['auto_rework', 'blocked', 'needs_human'].includes(outcome)) {
    return { kind: 'failed', label: '未通过', detail, stageId, reportId };
  }
  if (outcome === 'pass') return { kind: 'passed', label: '已通过', detail, stageId, reportId };
  return unchecked('报告尚无明确通过结论');
}
