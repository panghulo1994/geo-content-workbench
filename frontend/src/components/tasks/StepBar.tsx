import clsx from 'clsx';
import { Check, Lock, ShieldCheck } from 'lucide-react';
import { milestones } from '../../utils/labels';
import { resolveRunState, selectCurrentOpenGates } from '../../utils/runState';
import type { TaskView } from '../../api/types';
import { hasTopicCandidates, isTopicSelectionPending } from '../../utils/taskState';

type MilestoneStatus = 'done' | 'current' | 'human' | 'pending';

/**
 * 横向里程碑步骤条：6 个大阶段，一眼看清任务走到哪。
 */
export default function StepBar({ taskView }: { taskView: TaskView }) {
  const isActivelyRunning = resolveRunState(taskView).kind === 'running';

  if (taskView.task?.content_type === 'topic_analysis') {
    const pending = isTopicSelectionPending(taskView);
    const stageId = taskView.task?.current_stage || '';
    const stageStatuses = taskView.stage_statuses || [];
    const childCreated = (taskView.events || []).some(
      (e) => e.event_type === 'control.topic_child_created',
    );
    const confirmed = childCreated;

    const intakeCompleted = stageStatuses.find((s) => s.id === 'intake')?.status === 'completed';
    const researchCompleted = stageStatuses.find((s) => s.id === 'topic_research')?.status === 'completed';

    let step1Status: MilestoneStatus = intakeCompleted ? 'done' : stageId === 'intake' ? 'current' : 'pending';
    let step2Status: MilestoneStatus = researchCompleted ? 'done' : stageId === 'topic_research' ? 'current' : 'pending';
    let step3Status: MilestoneStatus = pending ? 'human' : confirmed ? 'done' : 'pending';

    if (step2Status === 'done' || step2Status === 'current' || step3Status === 'human' || step3Status === 'done') {
      step1Status = 'done';
    }
    if (step3Status === 'human' || step3Status === 'done') {
      step2Status = 'done';
    }

    const steps = [
      { label: '材料与方向', status: step1Status },
      { label: '生成候选', status: step2Status },
      { label: step3Status === 'human' ? '等你选题' : step3Status === 'done' ? '选题已确认' : '选题确认', status: step3Status },
    ];

    let helpText = '正在处理材料与分析方向...';
    if (stageId === 'topic_research') {
      helpText = '正在检索专业知识并生成候选选题...';
    } else if (step3Status === 'human') {
      helpText = '候选已生成，选择后才会开始事实核查和完整创作';
    } else if (step3Status === 'done') {
      helpText = '选题已确认，完整创作任务已创建';
    } else if (hasTopicCandidates(taskView)) {
      helpText = '候选已生成，父任务尚未就绪，暂不能确认选题';
    }

    return (
      <div
        className="flex-none border-b border-brand-line bg-brand-surface px-4 py-3 sm:px-6"
        aria-valuetext={helpText}
      >
        <div className="mx-auto flex min-w-[480px] max-w-xl items-center justify-between gap-4">
          {steps.map((step, index) => (
            <div
              key={step.label}
              aria-current={step.status === 'current' || step.status === 'human' ? 'step' : undefined}
              className="flex items-center gap-2 min-w-0"
            >
              <div
                className={clsx(
                  'tabular-nums grid h-6 w-6 flex-none place-items-center rounded-full text-[11px] font-semibold transition-all',
                  step.status === 'done' && 'bg-brand-teal text-white',
                  step.status === 'current' && 'border border-brand-teal bg-brand-surface text-brand-teal ring-2 ring-brand-teal/15',
                  step.status === 'current' && isActivelyRunning && 'stage-node-current',
                  step.status === 'human' && 'border border-brand-amber bg-brand-amberSubtle text-brand-amber ring-2 ring-brand-amber/15',
                  step.status === 'pending' && 'border border-brand-line bg-brand-subtle text-brand-tertiary',
                )}
              >
                {step.status === 'done' ? (
                  <Check size={12} strokeWidth={2.5} aria-hidden="true" />
                ) : step.status === 'human' ? (
                  <Lock size={11} aria-hidden="true" />
                ) : (
                  index + 1
                )}
              </div>
              <span
                className={clsx(
                  'text-[12px] font-medium truncate',
                  step.status === 'done' && 'text-brand-primary',
                  step.status === 'current' && 'text-brand-primary font-semibold',
                  step.status === 'human' && 'text-brand-amber font-semibold',
                  step.status === 'pending' && 'text-brand-tertiary',
                )}
              >
                {step.label}
              </span>
              {index < steps.length - 1 && (
                <div
                  className={clsx(
                    'h-px w-8 flex-none bg-brand-line mx-2',
                    step.status === 'current' && isActivelyRunning && 'stage-connector-active',
                  )}
                />
              )}
            </div>
          ))}
        </div>
        <p className="mt-1.5 text-center text-[11px] text-brand-tertiary">
          {helpText}
        </p>
      </div>
    );
  }

  const currentStageId = taskView.task?.current_stage || '';
  const stageStatuses = taskView.stage_statuses || [];
  const openGateStageIds = new Set(selectCurrentOpenGates(taskView).map((gate) => gate.stage_id));

  const getStatus = (stages: string[]): MilestoneStatus => {
    if (stages.some((sid) => openGateStageIds.has(sid))) return 'human';
    const allCompleted = stages.every((sid) => {
      const stage = stageStatuses.find((item) => item.id === sid);
      return stage?.status === 'completed';
    });
    if (allCompleted || taskView.task?.status === 'completed') return 'done';
    if (stages.includes(currentStageId)) return 'current';
    return 'pending';
  };

  const statuses = milestones.map((milestone) => getStatus(milestone.stages));
  const doneCount = statuses.filter((status) => status === 'done').length;
  const activeMilestoneIndex = statuses.findIndex(
    (status) => status === 'current' || status === 'human',
  );
  const compactMilestoneIndex = activeMilestoneIndex >= 0
    ? activeMilestoneIndex
    : Math.min(doneCount, milestones.length - 1);
  const compactMilestone = milestones[compactMilestoneIndex];
  const compactStatus = statuses[compactMilestoneIndex];
  const progressPercent = Math.round((doneCount / milestones.length) * 100);

  return (
    <div
      className="flex-none border-b border-brand-line bg-brand-surface px-4 py-2.5 sm:px-6"
      aria-valuetext={`当前进度: ${doneCount}/${milestones.length}`}
    >
      {/* 移动端紧凑展示 */}
      <div className="sm:hidden">
        <div className="flex items-center justify-between gap-3 text-xs">
          <span className="tabular-nums font-medium text-brand-primary">
            任务阶段进度：{doneCount}/{milestones.length} · 当前：
            {compactStatus === 'human' ? '等你确认' : compactMilestone.label}
          </span>
          <span className="tabular-nums text-brand-tertiary">{progressPercent}%</span>
        </div>
        <div className="mt-2 h-1 w-full overflow-hidden rounded-full bg-brand-subtle">
          <div
            className="h-full rounded-full bg-brand-teal transition-all duration-500"
            style={{ width: `${progressPercent}%` }}
          />
        </div>
      </div>

      {/* 桌面端横向极简里程碑 */}
      <div className="hidden overflow-x-auto px-6 py-3.5 custom-scrollbar sm:block">
        <div className="flex items-center justify-between gap-4 max-w-5xl mx-auto">
          <div className="flex items-center gap-2 flex-1 min-w-0">
            {milestones.map((milestone, index) => {
              const status = statuses[index];
              const isLast = index === milestones.length - 1;
              return (
                <div
                  key={milestone.id}
                  aria-current={status === 'current' || status === 'human' ? 'step' : undefined}
                  className="flex items-center gap-1.5 min-w-0 flex-1"
                >
                  <div
                    className={clsx(
                      'tabular-nums grid h-5 w-5 flex-none place-items-center rounded-full text-[10px] font-semibold transition-all',
                      status === 'done' && 'bg-brand-teal text-white',
                      status === 'current' && 'border border-brand-teal bg-brand-surface text-brand-teal ring-2 ring-brand-teal/15',
                      status === 'current' && isActivelyRunning && 'stage-node-current',
                      status === 'human' && 'border border-brand-amber bg-brand-amberSubtle text-brand-amber ring-2 ring-brand-amber/15',
                      status === 'pending' && 'border border-brand-line bg-brand-subtle text-brand-tertiary',
                    )}
                  >
                    {status === 'done' ? (
                      <Check size={11} strokeWidth={2.5} aria-hidden="true" />
                    ) : status === 'human' ? (
                      <Lock size={10} aria-hidden="true" />
                    ) : milestone.isSecurityBound && status === 'current' ? (
                      <ShieldCheck size={11} aria-hidden="true" />
                    ) : (
                      index + 1
                    )}
                  </div>
                  <span
                    className={clsx(
                      'text-[11px] font-medium truncate max-w-[84px]',
                      status === 'done' && 'text-brand-secondary',
                      status === 'current' && 'text-brand-primary font-semibold',
                      status === 'human' && 'text-brand-amber font-semibold',
                      status === 'pending' && 'text-brand-tertiary',
                    )}
                    title={milestone.label}
                  >
                    {status === 'human' ? '等你确认' : milestone.label}
                  </span>
                  {!isLast && (
                    <div
                      className={clsx(
                        'h-px flex-1 min-w-[12px] mx-1 transition-colors',
                        status === 'done' ? 'bg-brand-teal' : 'bg-brand-line',
                        status === 'current' && isActivelyRunning && 'stage-connector-active',
                      )}
                    />
                  )}
                </div>
              );
            })}
          </div>

          <div className="tabular-nums flex-none text-[11px] font-medium text-brand-tertiary pl-3 border-l border-brand-line">
            进度 {doneCount}/{milestones.length}
          </div>
        </div>
      </div>
    </div>
  );
}
