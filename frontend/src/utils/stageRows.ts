import type { TaskView } from '../api/types';
import { labelStage, milestones } from './labels.ts';
import { resolveRunState } from './runState.ts';

export type StageRowState = 'completed' | 'running' | 'idle' | 'waiting' | 'attention' | 'pending';

export type StageRow = {
  id: string;
  label: string;
  state: StageRowState;
  statusLabel: string;
  completedStages: number;
  totalStages: number;
  currentStageId?: string;
  detail: string;
  isHardGate: boolean;
  isSecurityBound: boolean;
};

function currentStatus(
  taskView: TaskView,
  runState: ReturnType<typeof resolveRunState>,
): Pick<StageRow, 'state' | 'statusLabel' | 'detail'> {
  const task = taskView.task;
  const stageName = labelStage(task?.current_stage);

  switch (runState.kind) {
    case 'running':
      return { state: 'running', statusLabel: '执行中', detail: stageName + '正在执行' };
    case 'idle':
      return { state: 'idle', statusLabel: '等待接续', detail: stageName + '等待接续' };
    case 'waiting':
      return { state: 'waiting', statusLabel: '等待人工', detail: stageName + '等待人工处理' };
    case 'lease_expired':
      return { state: 'attention', statusLabel: '执行中断', detail: stageName + '执行中断' };
    case 'stalled':
      return { state: 'attention', statusLabel: '推进停摆', detail: stageName + '推进停摆' };
    case 'attention':
      return { state: 'attention', statusLabel: '需要关注', detail: stageName + '需要关注' };
    case 'terminal':
      return task?.status === 'cancelled'
        ? { state: 'attention', statusLabel: '任务已取消', detail: '任务已取消' }
        : { state: 'completed', statusLabel: '已完成', detail: '任务已完成' };
  }
}

/**
 * 将 22 个工作流阶段聚合成 6 条只读总览。
 * 只有后端明确返回 `completed` 才计入完成，未知值不做乐观推断。
 */
export function buildStageRows(
  taskView: TaskView,
  options?: { now?: number; stalledAfterMs?: number },
): StageRow[] {
  const task = taskView.task;
  if (!task || task.content_type === 'topic_analysis') return [];

  const completedStageIds = new Set(
    (taskView.stage_statuses || [])
      .filter((stage) => stage?.status === 'completed')
      .map((stage) => stage.id),
  );
  const resolved = resolveRunState(taskView, options);
  const activeMilestoneId = milestones.find((milestone) =>
    milestone.stages.includes(task.current_stage),
  )?.id;

  return milestones.map((milestone) => {
    const explicitCompletedStages = milestone.stages.filter((stageId) =>
      completedStageIds.has(stageId),
    ).length;
    const allExplicitlyCompleted = explicitCompletedStages === milestone.stages.length;
    const taskCompleted = task.status === 'completed';
    const isCurrent = milestone.id === activeMilestoneId;
    const completedStages = taskCompleted ? milestone.stages.length : explicitCompletedStages;

    let presentation: Pick<StageRow, 'state' | 'statusLabel' | 'detail'> = {
      state: 'pending',
      statusLabel: '未开始',
      detail:
        completedStages > 0
          ? `${completedStages}/${milestone.stages.length} 个阶段已完成`
          : '等待前置阶段',
    };

    if (allExplicitlyCompleted || taskCompleted) {
      presentation = {
        state: 'completed',
        statusLabel: '已完成',
        detail: `${milestone.stages.length}/${milestone.stages.length} 个阶段已完成`,
      };
    } else if (isCurrent) {
      presentation = currentStatus(taskView, resolved);
    }

    return {
      id: milestone.id,
      label: milestone.label,
      ...presentation,
      completedStages,
      totalStages: milestone.stages.length,
      currentStageId: isCurrent ? task.current_stage : undefined,
      isHardGate: Boolean(milestone.isHardGate),
      isSecurityBound: Boolean(milestone.isSecurityBound),
    };
  });
}
