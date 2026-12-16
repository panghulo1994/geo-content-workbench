import { lazy, Suspense, useEffect, useRef, useState } from 'react';
import { toast } from 'sonner';
import { useSWRConfig } from 'swr';
import { BarChart3, CheckCircle2, Chrome, Package, RefreshCw } from 'lucide-react';
import { fetcher, useAgents, useTasks } from '../../api/fetcher';
import { labelTargetPlatforms, labelTaskStatus } from '../../utils/formatters';
import Badge from '../ui/Badge';
import Button from '../ui/Button';
import MetricCard from '../ui/MetricCard';
import Drawer from '../ui/Drawer';
import EmptyStage from './EmptyStage';
import StepBar from './StepBar';
import RunStatus from './RunStatus';
import StageRowsPanel from './StageRowsPanel';
import StageTimingPanel from './StageTimingPanel';
import GatePanel from './GatePanel';
import ArtifactPanel from './ArtifactPanel';
import FactEvidenceRework from './FactEvidenceRework';
import { HumanInterventionReview, SupervisionDiagnostics, SupervisionPanel, failureCountLabel, latestStageExecutionError } from './SupervisionDelivery';
import CommunityHandoffPanel from './CommunityHandoffPanel';
import { IS_COMMUNITY_BUILD } from '../../buildVariant';
const StandardPlatformDeliveryBoard = IS_COMMUNITY_BUILD
  ? null
  : lazy(() => import('../../CommunityUnavailable'));
const StandardFirstCommentExecutionPanel = IS_COMMUNITY_BUILD
  ? null
  : lazy(() => import('../../CommunityUnavailable'));
import TopicResultPanel from './TopicResultPanel';
import PerformanceReviewCard from './PerformanceReviewCard';
import type { TaskStatus, TaskView } from '../../api/types';
import { hasTopicCandidates, isTopicSelectionPending } from '../../utils/taskState';
import { labelStage } from '../../utils/labels';
import { autoAdvanceTask, describeAdvancePause } from '../../utils/advance';
import { countPendingFirstCommentPlatforms } from '../../utils/firstCommentPresentation';
import { findActiveStageRun, formatElapsed, isDraftEvidenceBlocked, selectCurrentOpenGates } from '../../utils/runState';
import { selectTaskQuality } from '../../utils/taskQuality';
import { useSetView } from '../layout/ViewContext';
import { isMigrationReadOnly } from '../../utils/migrationIsolation';
import MigrationReadOnlyContent from './MigrationReadOnlyContent';

const DialogueReviewPanel = IS_COMMUNITY_BUILD ? null : lazy(() => import('../../CommunityUnavailable'));
const MediaRecoveryPlan = IS_COMMUNITY_BUILD ? null : lazy(() => import('../../CommunityUnavailable'));

function statusTone(status?: TaskStatus): 'success' | 'warning' | 'danger' | 'neutral' | 'info' {
  switch (status) {
    case 'running':
      return 'info';
    case 'waiting_human':
    case 'waiting_input':
    case 'needs_revision':
      return 'warning';
    case 'blocked':
      return 'danger';
    case 'completed':
      return 'success';
    default:
      return 'neutral';
  }
}

export default function TaskMainStage() {
  const { data: taskView, mutate } = useTasks();
  const { mutate: globalMutate } = useSWRConfig();
  const { data: agentsView } = useAgents();
  const setView = useSetView();
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [humanReviewOpen, setHumanReviewOpen] = useState(false);
  const [isFinishing, setIsFinishing] = useState(false);
  const [isRunning, setIsRunning] = useState(false);
  const lastAutoOpenedReview = useRef('');
  const currentTask = taskView?.task;
  const migrationReadOnly = isMigrationReadOnly(currentTask);
  const needsHumanReview = taskView?.supervision?.status === 'needs_human';
  const humanReviewKey = currentTask
    ? `${currentTask.task_id}:${taskView?.supervision?.report?.stage_id || ''}:${currentTask.execution_epoch}:${taskView?.supervision?.report?.summary || ''}`
    : '';

  useEffect(() => {
    if (migrationReadOnly || !needsHumanReview || !humanReviewKey || lastAutoOpenedReview.current === humanReviewKey) return;
    lastAutoOpenedReview.current = humanReviewKey;
    setHumanReviewOpen(true);
  }, [humanReviewKey, needsHumanReview, migrationReadOnly]);

  // 真实执行耗时：按当前阶段执行租约的起始时间显示，不用估算。
  const activeStageRun = taskView ? findActiveStageRun(taskView) : undefined;
  const [elapsedTick, setElapsedTick] = useState(() => Date.now());
  useEffect(() => {
    if (!activeStageRun || taskView?.task?.status !== 'running') return;
    const timer = setInterval(() => setElapsedTick(Date.now()), 5000);
    return () => clearInterval(timer);
  }, [activeStageRun?.stage_run_id, taskView?.task?.status]);
  const runningSince = activeStageRun?.started_at ? Date.parse(activeStageRun.started_at) : Number.NaN;
  const runningElapsedSeconds = Number.isFinite(runningSince)
    ? Math.max(0, Math.floor((elapsedTick - runningSince) / 1000))
    : null;

  if (!taskView || !currentTask) {
    return <EmptyStage />;
  }

  const task = currentTask;
  const artifacts = taskView.active_artifacts || [];
  const quality = selectTaskQuality(taskView);
  const topicSelectionPending = isTopicSelectionPending(taskView);
  const showTopicCandidates = task.content_type === 'topic_analysis' && hasTopicCandidates(taskView);
  const displayTitle = topicSelectionPending
    ? task.title.replace(/\s*·\s*完整创作\s*$/, ' · 选题确认')
    : task.title;
  const hasOpenGate = selectCurrentOpenGates(taskView).length > 0;
  // 交付前质检暂停时，主操作是预览板的「确认交付包」，隐藏头部推进按钮避免误点
  const pausedAtPrefill = task.current_stage === 'prefill_gate' && !hasOpenGate;
  // ready + prefill_gate 在后端看是「待运行」，但对用户其实是「等你点确认」，
  // 头部必须显示成等待人工，否则看上去像后台还在慢慢跑。
  const displayStatus =
    topicSelectionPending || pausedAtPrefill ? 'waiting_human' : task.status;
  const inFirstCommentStage = !IS_COMMUNITY_BUILD && (
    task.current_stage === 'first_comment_fill' || task.current_stage === 'first_comment_publish_gate'
  );
  // 填充阶段阻断时，主操作是底部「跳过填充」按钮，隐藏头部推进按钮避免误触 /recover 重试
  const fillStageBlocked = !IS_COMMUNITY_BUILD &&
    (task.current_stage === 'safe_fill' || task.current_stage === 'fill_verify') &&
    (task.status === 'blocked' || task.status === 'needs_revision');
  // 首评阻断时隐藏头部「继续推进」，改走底部恢复卡，避免两个入口并存
  const commentFillBlocked = !IS_COMMUNITY_BUILD &&
    task.current_stage === 'first_comment_fill' &&
    (task.status === 'blocked' || task.status === 'needs_revision');
  const pendingFirstCommentCount = IS_COMMUNITY_BUILD
    ? 0
    : countPendingFirstCommentPlatforms(artifacts, taskView.tool_operations || []);
  const taskStatusLabel = topicSelectionPending
    ? '等待选题确认'
    : pausedAtPrefill
    ? '等你确认交付包'
    : commentFillBlocked
      ? pendingFirstCommentCount > 0
        ? `首评有${pendingFirstCommentCount}个平台待处理`
        : '首评待处理'
      : labelTaskStatus(task.status);
  const draftEvidenceBlocked = isDraftEvidenceBlocked(task, taskView.errors);
  const canRun = !topicSelectionPending && !needsHumanReview && !hasOpenGate && !pausedAtPrefill && !fillStageBlocked && !commentFillBlocked && !draftEvidenceBlocked && !['completed', 'cancelled', 'waiting_human', 'waiting_input'].includes(task.status);

  const runTask = async () => {
    if (isRunning || migrationReadOnly) return;
    setIsRunning(true);
    try {
      const isRecovery = task.status === 'blocked' || task.status === 'needs_revision';
      const result = await autoAdvanceTask(task.task_id, {
        mutate,
        recoveryMode: isRecovery ? 'operator' : 'auto',
      });
      if (result.outcome === 'error') {
        throw result.error instanceof Error ? result.error : new Error('自动推进失败');
      }
      if (result.outcome === 'needs_operator') {
        toast.warning(result.reason || '本次恢复已停止，请核对当前阶段后再决定');
      } else if (result.outcome === 'pause' && isRecovery) {
        toast.warning(`未能继续推进：当前状态 ${result.status || '未知'}（阶段 ${result.stage || '未知'}），请检查环境或平台登录状态后重试`);
      } else if (result.outcome === 'pause') {
        toast.info(describeAdvancePause(result.stage), { duration: 8000 });
      }
    } catch (error: unknown) {
      toast.error(`推进失败：${error instanceof Error ? error.message : '未知错误'}`);
    } finally {
      setIsRunning(false);
    }
  };

  const finishCurrentTask = async () => {
    if (isFinishing) return;
    setIsFinishing(true);
    try {
      await fetcher('/api/tasks/current/clear', { method: 'POST', body: JSON.stringify({ task_id: task.task_id }) });
      await mutate();
      await globalMutate('/api/tasks/history');
      toast.success(migrationReadOnly ? '已关闭当前历史任务，原记录保持不变，可创建新任务' : '任务已结束并归入历史，可随时发起新任务');
      setView('tasks');
    } catch (error: unknown) {
      toast.error(`结束任务失败：${error instanceof Error ? error.message : '未知错误'}`);
    } finally {
      setIsFinishing(false);
    }
  };

  if (migrationReadOnly) {
    return (
      <main className="flex h-full flex-col gap-5 overflow-y-auto p-6">
        <header className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h1 className="text-[16px] font-bold text-brand-primary">{task.title || '未命名任务'}</h1>
            <p className="mt-1 text-[12px] text-brand-secondary">迁移时状态：{labelTaskStatus(task.status)} · {labelStage(task.current_stage)}</p>
          </div>
          <Button variant="secondary" size="sm" loading={isFinishing} onClick={() => void finishCurrentTask()}>
            关闭此历史任务，开始新任务
          </Button>
        </header>
        <MigrationReadOnlyContent taskView={taskView} />
        <StageTimingPanel taskView={taskView} />
      </main>
    );
  }

  return (
    <div className="flex h-full min-h-0 flex-col overflow-hidden">
      {/* 任务头：标题 + 状态 + 操作 */}
      <header className="flex flex-none flex-wrap items-center gap-x-4 gap-y-3 border-b border-brand-ink/6 bg-brand-surface px-6 py-4">
        <div className="flex min-w-0 flex-1 items-center gap-3">
          <Badge tone={statusTone(displayStatus)} dot pulse={displayStatus === 'running'}>
            {taskStatusLabel}
          </Badge>
          {runningElapsedSeconds !== null && (
            <span className="text-[11px] font-medium text-brand-secondary" title="按当前阶段执行租约的起始时间计算">
              已运行 {formatElapsed(runningElapsedSeconds)}
            </span>
          )}
          <div className="min-w-0">
            <h1 className="truncate text-[16px] font-bold tracking-tight text-brand-primary" title={displayTitle}>
              {displayTitle || '未命名任务'}
            </h1>
            <p className="mt-0.5 truncate text-[12px] text-brand-tertiary">
              第 {task.execution_epoch || 1} 轮 · {labelTargetPlatforms(task.target_platforms)}
            </p>
          </div>
        </div>

        <div className="flex flex-none items-center gap-2">
          <Button variant="secondary" size="sm" onClick={() => setDrawerOpen(true)}>
            <Package size={14} />
            产物（{artifacts.length}）
          </Button>
          {needsHumanReview && (
            <Button size="sm" onClick={() => setHumanReviewOpen(true)}>
              查看并处理
            </Button>
          )}
          {!isFinishing && task.status !== 'running' && (
            <Button variant="secondary" size="sm" loading={isFinishing} onClick={() => void finishCurrentTask()}>
              <CheckCircle2 size={14} />
              结束本次任务
            </Button>
          )}
          {!isFinishing && task.status === 'running' && (
            <Button variant="secondary" size="sm" loading={isFinishing} onClick={() => void finishCurrentTask()}>
              <CheckCircle2 size={14} />
              强制结束
            </Button>
          )}
        </div>
      </header>

      {/* 横向里程碑 */}
      <StepBar taskView={taskView} />

      {/* 主内容区 */}
      <main className="flex-1 min-h-0 overflow-y-auto custom-scrollbar">
        <div
          className={`mx-auto flex w-full flex-col gap-4 p-3 pb-16 sm:p-5 sm:pb-20 lg:p-8 lg:pb-24 xl:p-10 xl:pb-28 ${
            topicSelectionPending ? 'max-w-[1600px]' : 'max-w-[1600px] gap-5'
          }`}
        >
          {/* 第一层：创作流水线 3 列平铺 KPI (Tremor 风格跳动微度量) */}
          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
            <MetricCard
              title="流水线运行状态"
              value={taskStatusLabel}
              subtext={`第 ${task.execution_epoch || 1} 轮 · ${task.current_stage ? labelStage(task.current_stage) : '初始化'}`}
              status={task.status === 'completed' ? 'success' : task.status === 'running' ? 'warning' : 'neutral'}
              statusLabel={task.status === 'running' ? '执行中' : task.status === 'completed' ? '全流程闭环' : '等待推进'}
            />
            <MetricCard
              title="阶段质检结果"
              value={quality.label}
              subtext={`${quality.stageId ? `${labelStage(quality.stageId)} · ` : ''}${quality.detail}`}
              status={quality.kind === 'passed' ? 'success' : quality.kind === 'failed' ? 'error' : quality.kind === 'stale' ? 'warning' : 'neutral'}
              statusLabel={quality.stageId ? `${labelStage(quality.stageId)}验收` : '等待有效报告'}
            />
            <MetricCard
              title="生成产物总计"
              value={`${artifacts.length} 件`}
              subtext={`覆盖 ${labelTargetPlatforms(task.target_platforms)}`}
              status={artifacts.length > 0 ? 'success' : 'neutral'}
              statusLabel={artifacts.length > 0 ? '底稿已就绪' : '等待产出'}
            />
          </div>
          {topicSelectionPending && (
            <p className="rounded-xl border border-brand-amber/25 bg-brand-amberSubtle px-3 py-2 text-[12px] font-medium text-brand-amber">
              候选已生成：长文和微头条各选 1 个后开始创作。
            </p>
          )}
          {hasOpenGate && !topicSelectionPending && (
            <p className="rounded-xl border border-brand-amber/25 bg-brand-amberSubtle px-4 py-2.5 text-[13px] font-medium text-brand-amber">
              流程已暂停，完成下方确认后自动继续。
            </p>
          )}

          {!topicSelectionPending && (
            <RunStatus
              taskView={taskView}
              agentsView={agentsView}
              isRunning={isRunning}
              onContinue={canRun ? () => void runTask() : undefined}
            />
          )}
          {showTopicCandidates && <TopicResultPanel taskView={taskView} artifacts={artifacts} />}
          {!topicSelectionPending && DialogueReviewPanel && (
            <Suspense fallback={null}><DialogueReviewPanel taskView={taskView} /></Suspense>
          )}
          {!topicSelectionPending && <GatePanel taskView={taskView} artifacts={artifacts} />}
          {!IS_COMMUNITY_BUILD && !topicSelectionPending && StandardFirstCommentExecutionPanel && (task.current_stage === 'first_comment_fill' || task.current_stage === 'first_comment_publish_gate') && (
            <Suspense fallback={null}><StandardFirstCommentExecutionPanel
              taskView={taskView}
              isRunning={isRunning}
              onRetry={() => void runTask()}
            /></Suspense>
          )}
          {MediaRecoveryPlan && !hasOpenGate && !isRunning && !activeStageRun && task.current_stage === 'media_production' &&
            (task.status === 'blocked' || task.status === 'needs_revision') && (
              <Suspense fallback={null}><MediaRecoveryPlan key={task.task_id + ':' + task.revision + ':' + task.execution_epoch}
                task={task} error={latestStageExecutionError(taskView.errors)} /></Suspense>
            )}
          {!hasOpenGate && !commentFillBlocked && (task.status === 'blocked' || task.status === 'needs_revision') && (
            <BlockedRecoveryCard
              task={task}
              errors={taskView.errors || []}
              supervision={taskView.supervision}
              isRunning={isRunning}
              isStageActive={Boolean(activeStageRun)}
              onRetry={() => void runTask()}
              onRequestRework={() => setHumanReviewOpen(true)}
            />
          )}
          {!topicSelectionPending && <StageRowsPanel taskView={taskView} />}
          <section className="focus-engineering-ledger rounded-2xl border border-brand-line bg-brand-surface"><StageTimingPanel taskView={taskView} /></section>
          {!topicSelectionPending && inFirstCommentStage ? (
            <details className="rounded-2xl border border-brand-ink/8 bg-brand-surface px-5 py-3 shadow-platform-card">
              <summary className="cursor-pointer select-none text-[12px] font-medium text-brand-secondary">
                查看上一阶段验收与交付预览
              </summary>
              <div className="mt-4 flex flex-col gap-4">
                <SupervisionPanel taskView={taskView} onOpenReview={() => setHumanReviewOpen(true)} />
                {!IS_COMMUNITY_BUILD && StandardPlatformDeliveryBoard && <Suspense fallback={null}><StandardPlatformDeliveryBoard taskView={taskView} /></Suspense>}
              </div>
            </details>
          ) : !topicSelectionPending ? (
            <>
              <SupervisionPanel taskView={taskView} onOpenReview={() => setHumanReviewOpen(true)} />
              {IS_COMMUNITY_BUILD
                ? <CommunityHandoffPanel taskView={taskView} />
                : !IS_COMMUNITY_BUILD && StandardPlatformDeliveryBoard
                  ? <Suspense fallback={null}><StandardPlatformDeliveryBoard taskView={taskView} /></Suspense>
                  : null}
            </>
          ) : null}
          {!topicSelectionPending && <PerformanceReviewCard taskView={taskView} artifacts={artifacts} />}
          {task.status === 'waiting_input' && task.current_stage === 'data_review' && (
            <div className="rounded-2xl border border-brand-teal/20 bg-brand-tealSubtle px-5 py-4">
              <div className="flex items-start gap-3">
                <div className="grid h-9 w-9 flex-none place-items-center rounded-xl bg-brand-tealSoft text-brand-teal">
                  <BarChart3 size={16} />
                </div>
                <div>
                  <p className="text-[13px] font-semibold text-brand-primary">本轮内容生产、发布确认与自评流程已走完</p>
                  <p className="mt-1 text-[12px] leading-relaxed text-brand-secondary">
                    当前等待后续真实平台数据；本轮交付、自评记录与发布证据已保留，缺失指标不会补成零。
                  </p>
                </div>
              </div>
            </div>
          )}
        </div>
      </main>

      {/* 产物抽屉 */}
      <Drawer open={drawerOpen} onOpenChange={setDrawerOpen} title={`任务产物（${artifacts.length}）`}>
        <div className="p-4">
          <ArtifactPanel
            artifacts={artifacts}
            taskId={task.task_id}
            targetPlatforms={task.target_platforms}
          />
        </div>
      </Drawer>

      <Drawer
        open={humanReviewOpen}
        onOpenChange={setHumanReviewOpen}
        title={`人工审阅：${labelStage(taskView.supervision?.report?.stage_id)}`}
        width={760}
      >
        <HumanInterventionReview
          taskView={taskView}
          artifacts={artifacts}
          onClose={() => setHumanReviewOpen(false)}
        />
      </Drawer>

    </div>
  );
}

export function BlockedRecoveryCard({
  task,
  errors,
  supervision,
  isRunning,
  isStageActive = false,
  onRetry,
  onRequestRework,
}: {
  task: NonNullable<TaskView['task']>;
  errors: NonNullable<TaskView['errors']>;
  supervision?: TaskView['supervision'];
  isRunning: boolean;
  isStageActive?: boolean;
  onRetry: () => void;
  onRequestRework: () => void;
}) {
  const [isOpeningBrowser, setIsOpeningBrowser] = useState(false);
  const isCommentFill = !IS_COMMUNITY_BUILD && task.current_stage === 'first_comment_fill';
  const isFillBlocked = !IS_COMMUNITY_BUILD && (
    task.current_stage === 'safe_fill' || task.current_stage === 'fill_verify' || isCommentFill
  );
  const latestError = errors.length > 0 ? errors[errors.length - 1] : undefined;
  const errorCode = latestError?.code;
  const errorMessage = latestError?.message;
  const executionError = latestStageExecutionError(errors);
  // 后端 recover_task 只在「阻断错误所在阶段 == 当前阶段」时才允许重试；
  // 自动返工把当前阶段改成回退目标后，再点「继续推进」必被 TASK_BLOCKED 拒绝。
  const blockedByOtherStage =
    task.status === 'blocked' &&
    Boolean(latestError?.stage_id) &&
    latestError?.stage_id !== task.current_stage;
  const reportStage = latestError?.stage_id || supervision?.report?.stage_id;
  const retryCount = supervision?.report?.retry_count ?? supervision?.retry_count ?? 0;
  const maxRetries = supervision?.report?.max_retries ?? supervision?.max_retries ?? 0;
  const retriesExhausted = maxRetries > 0 && retryCount >= maxRetries;
  const budgetError = errorCode === 'STAGE_RETRY_BUDGET_EXHAUSTED' || errorCode === 'SAME_ERROR_BUDGET_EXHAUSTED'
    ? errorCode
    : undefined;
  const autoReworkStopped =
    task.status === 'blocked' && supervision?.status === 'auto_rework';
  const needsHumanRework = blockedByOtherStage || retriesExhausted || autoReworkStopped || Boolean(budgetError);

  const openBrowser = async () => {
    if (isOpeningBrowser) return;
    setIsOpeningBrowser(true);
    try {
      const result = (await fetcher('/api/studio/browser/ensure', {
        method: 'POST',
        body: JSON.stringify({}),
      })) as { ok?: boolean } | null;
      if (result?.ok) {
        toast.success('专用浏览器已拉起，登录平台后台后点「重试推进」');
      } else {
        // 企业专用浏览器 CDP 端口 9245（历史文案曾写母体的 9244，勿回退）
        toast.warning('浏览器拉起命令已执行，请确认 9245 窗口已打开并登录平台后台');
      }
    } catch (error: unknown) {
      toast.error(`打开专用浏览器失败：${error instanceof Error ? error.message : '未知错误'}`);
    } finally {
      setIsOpeningBrowser(false);
    }
  };

  if (!isFillBlocked) {
    return (
      <div className="rounded-2xl border border-brand-red/20 bg-brand-redSubtle px-5 py-4 text-[13px] text-brand-red">
        {blockedByOtherStage ? (
          <>
            任务已阻断：失败发生在「{labelStage(reportStage)}」，
            系统已停止自动返工，当前阶段是「{labelStage(task.current_stage)}」。
            {retryCount > 0 && ` ${failureCountLabel(retryCount, maxRetries)}。`}
            此时点「继续推进」会被后端拒绝（TASK_BLOCKED）；请点下面的按钮打开人工审阅，
            写明修复要求后点「按我的说明重新生成」。
          </>
        ) : needsHumanRework ? (
          <>
            任务已阻断：
            系统已停止自动返工。
            {retryCount > 0 && ` ${failureCountLabel(retryCount, maxRetries)}。`}
            {budgetError && ` 已记录错误：${budgetError}。`}
            请点下面的按钮打开人工审阅，写明修复要求后点「按我的说明重新生成」。
          </>
        ) : (
          <>{task.status === 'needs_revision' ? '任务需要调整。' : '任务已阻断。'}请根据具体错误检查后再决定如何继续。</>
        )}
        {executionError && (
          <p className="mt-2 rounded-lg bg-brand-surface px-2.5 py-2 text-[11px] leading-relaxed text-brand-secondary">
            {executionError.stage_id && <>阶段：{labelStage(executionError.stage_id)} · </>}
            {executionError.code && <strong>{executionError.code}</strong>}
            {executionError.message && `${executionError.code ? '：' : ''}${executionError.message}`}
          </p>
        )}
        <SupervisionDiagnostics supervision={supervision} />
        {!isRunning && !isStageActive && isDraftEvidenceBlocked(task, errors) && (
          <FactEvidenceRework
            key={`${task.task_id}:${task.execution_epoch}`}
            taskId={task.task_id}
            executionEpoch={task.execution_epoch}
          />
        )}
        {needsHumanRework && (
          <div className="mt-3">
            <Button size="sm" variant="secondary" onClick={onRequestRework}>
              <RefreshCw size={14} />
              写明修复要求并退回重做
            </Button>
          </div>
        )}
      </div>
    );
  }

  return (
    <div className="rounded-2xl border border-brand-amber/25 bg-brand-amberSubtle px-5 py-4">
      <p className="text-[13px] font-semibold text-brand-primary">
        {isCommentFill ? '首评填写被暂停' : '平台填充被暂停'}
      </p>
      <p className="mt-1 text-[12px] leading-relaxed text-brand-secondary">
        {errorCode === 'COMMENT_FILL_PARTIAL' || (isCommentFill && errorCode === 'COMMENT_FILL_UNAVAILABLE')
          ? '部分平台首评还没填完。已填入的不会重填；失败的可在上方执行台逐个重试，或先打开专用浏览器后点「自动恢复并继续」。'
          : errorCode === 'PLATFORM_FILL_INCOMPLETE'
          ? '部分平台草稿已完成，系统已保留逐平台回执。请在交付预览中查看失败平台及其原因；已成功的平台不会被重复填充。'
          : errorCode === 'RECOVERY_NOT_CONFIRMED'
            ? '上次写入结果无法确认。系统已停止自动重放，避免覆盖现有草稿；请按平台卡片中的错误信息核对对应草稿。'
            : errorCode === 'PREFLIGHT_BLOCKED'
              ? '平台预检未通过。请在交付预览中查看具体平台和规则，不是所有平台都需要重新登录。'
              : isCommentFill
                ? '首评填写被暂停。请确认专用浏览器已打开并登录各平台后，再点「自动恢复并继续」。'
                : '平台填充被暂停。请查看下方平台卡片中的具体错误；浏览器未启动或未登录只是其中一种可能。'}
      </p>
      {errorCode && (
        <p className="mt-2 rounded-lg bg-brand-surface px-2.5 py-2 text-[11px] leading-relaxed text-brand-secondary">
          <strong>{errorCode}</strong>{errorMessage ? `：${errorMessage}` : ''}
        </p>
      )}
      <div className="mt-3.5 flex flex-wrap items-center gap-2.5">
        <Button variant="secondary" size="sm" loading={isOpeningBrowser} onClick={() => void openBrowser()}>
          {!isOpeningBrowser && <Chrome size={14} />}
          打开专用浏览器
        </Button>
        <Button size="sm" loading={isRunning} onClick={onRetry}>
          {!isRunning && <RefreshCw size={13} />}
          {isFillBlocked ? '自动恢复并继续' : '继续推进'}
        </Button>
      </div>
    </div>
  );
}
