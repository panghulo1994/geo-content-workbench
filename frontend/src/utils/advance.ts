import { fetcher, isRequestTimeoutError } from '../api/fetcher';
import type { OperatorRun, TaskView } from '../api/types';
import { IS_COMMUNITY_BUILD } from '../buildVariant';

/**
 * 自动推进引擎：确认之后直接跑到底，只在「必须人工」的节点停。
 *
 * 暂停点：
 * - prefill_gate（交付前质检）：停下来给用户看多平台预览，确认交付包后再继续；
 * - manual_publish_gate（发布总审）：先让后端打开人工门禁，再停下；
 * - waiting_human / waiting_input / needs_human 等人工态；
 * - completed / cancelled。
 *
 * 实现：逐步（max_steps=1）驱动后端执行器，每步后刷新视图；
 * 填充与首评阻断必须由用户明确点击恢复，自动推进不会代替用户做决定。
 */

// prefill_gate 必须停下来给用户看多平台完整预览，
// 严禁未确认前自动进入交付；manual_publish_gate 必须执行一次
const PAUSE_BEFORE_STAGES = IS_COMMUNITY_BUILD
  ? new Set(['prefill_gate'])
  : new Set(['prefill_gate', 'safe_fill']);
const TERMINAL_STATUSES = new Set([
  'completed',
  'cancelled',
  'waiting_human',
  'waiting_input',
]);
const RECOVER_STATUSES = new Set(['blocked', 'needs_revision']);
const NO_AUTO_RECOVER_STAGES = IS_COMMUNITY_BUILD
  ? new Set<string>()
  : new Set(['safe_fill', 'fill_verify', 'first_comment_fill']);
const IN_FLIGHT_STATUSES = new Set(['advanced', 'running', 'ready', 'leased']);

const MAX_AUTO_RECOVER_PER_STAGE = 2;
const MAX_AUTO_STEPS = 40;
const INITIAL_BACKOFF_MS = 500;
const MAX_BACKOFF_MS = 8000;
// 客户端预算先到时（例如模型降级链耗时超过 fetch 超时），
// 转入观察模式：只读轮询，直到服务端本次执行真正结束，再继续下一步。
const SETTLE_POLL_MS = 5000;
// 请求侧已等过有界窗口，观察期首几次用短间隔尽快接上，随后放宽。
const SETTLE_POLL_LADDER_MS = [400, 1000, 2000, SETTLE_POLL_MS];
const SETTLE_MAX_WAIT_MS = 90 * 60 * 1000;

type Mutate = () => Promise<unknown> | unknown;

function sleep(ms: number): Promise<void> {
  const { promise, resolve } = Promise.withResolvers<void>();
  setTimeout(resolve, ms);
  return promise;
}

/**
 * 客户端超时后的只读观察：轮询任务视图，直到服务端本次执行真正结束。
 * 期间绝不重发 run/recover（服务端也有防重复闸门）；只读轮询失败不改变结论。
 */
async function waitForRunSettle(
  taskId: string,
  mutate?: Mutate,
): Promise<'settled' | 'gone'> {
  const deadline = Date.now() + SETTLE_MAX_WAIT_MS;
  let pollIndex = 0;
  while (Date.now() < deadline) {
    const delay = SETTLE_POLL_LADDER_MS[Math.min(pollIndex, SETTLE_POLL_LADDER_MS.length - 1)];
    pollIndex += 1;
    await sleep(delay);
    let view: TaskView | null = null;
    try {
      view = (await fetcher('/api/tasks/current')) as TaskView | null;
    } catch {
      continue;
    }
    const task = view?.task;
    if (!task || task.task_id !== taskId) return 'gone';
    if (mutate) await mutate();
    if (!view?.run_in_flight) return 'settled';
  }
  return 'settled';
}

export type AdvanceResult = {
  /** needs_operator=必须由用户明确决定是否恢复 */
  outcome: 'pause' | 'terminal' | 'error' | 'max' | 'gone' | 'needs_operator';
  stage?: string;
  status?: string;
  error?: unknown;
  reason?: string;
  /** 任务被运营 Agent 持有时为 true：旧入口已停止推进，不得重试。 */
  operatorOwned?: boolean;
  /** error.details.run_id / 探测到的 run；用于跳转运营面板接管。 */
  runId?: string;
  takeover?: string;
};

/** 任务当前的运营 Agent 持有信息（来自 GET /api/operator/runs）。 */
export type OperatorOwnership = {
  runId: string;
  state: string;
  takeover: string;
};

export type OperatorOwnershipProbe = (taskId: string) => Promise<OperatorOwnership | null>;

/**
 * 应用外壳可在确认运营功能启用后注入默认探测（当前由全局 OperatorPanel 完成）。
 * 未注入时行为与引入运营 Agent 前完全一致，仍由 409 仲裁兜底。
 */
let defaultOwnershipProbe: OperatorOwnershipProbe | null = null;

export function setDefaultOperatorOwnershipProbe(probe: OperatorOwnershipProbe | null) {
  defaultOwnershipProbe = probe;
}

const OPERATOR_ACTIVE_STATES: Record<string, boolean> = {
  queued: true,
  running: true,
  waiting_dependency: true,
  waiting_user: true,
  pausing: true,
  paused: true,
  reconciling: true,
};

/**
 * 可直接注入 autoAdvanceTask 的持有探测：存在同任务的非终态运营 run 即视为持有。
 * 未启用运营功能的部署（404）由调用方的 try/catch 兜底为 null。
 */
export const detectOperatorOwnership: OperatorOwnershipProbe = async (taskId) => {
  const result = (await fetcher('/api/operator/runs?limit=50')) as
    | { runs?: OperatorRun[] }
    | null;
  const run = (result?.runs ?? []).find(
    (item) => item.task_id === taskId && OPERATOR_ACTIVE_STATES[item.state] === true,
  );
  return run
    ? {
        runId: run.run_id,
        state: run.state,
        takeover: `/api/operator/runs/${run.run_id}/takeover`,
      }
    : null;
};

/** 从 fetcher 的 ApiError 中取出后端错误码与 details，不依赖具体错误类。 */
function operatorConflict(error: unknown): { code?: string; details?: unknown } {
  const candidate = error as
    | { info?: { error?: { code?: unknown; details?: unknown } } }
    | null;
  const payload = candidate?.info?.error;
  return {
    code: typeof payload?.code === 'string' ? payload.code : undefined,
    details: payload?.details,
  };
}

function operatorOwnedResult(
  held: OperatorOwnership | null,
  stage: string | undefined,
  status: string | undefined,
): AdvanceResult {
  const runId = held?.runId;
  return {
    outcome: 'needs_operator',
    operatorOwned: true,
    runId,
    takeover: held?.takeover,
    stage,
    status,
    reason: runId
      ? `任务正由运营 Agent 推进（运行 ${runId}）。旧入口已停止重试；请到「运营 Agent」面板暂停或接管后再继续。`
      : '任务正由运营 Agent 推进。旧入口已停止重试；请到「运营 Agent」面板暂停或接管后再继续。',
  };
}

type AdvanceOptions = {
  mutate?: Mutate;
  skipPauseFor?: string | string[];
  /** 仅供明确的用户点击恢复动作使用；不会从自主推进中推断。 */
  recoveryMode?: 'auto' | 'operator';
  /**
   * 可注入的「任务是否由运营 Agent 持有」判断，每步写动作前调用。
   * 不传时使用应用外壳注入的默认探测；若没有默认探测则不做额外请求，
   * 保持原有非 Agent 行为，仍由 409 仲裁兜底。
   */
  operatorOwnership?: OperatorOwnershipProbe | null;
};

/**
 * 暂停点的人话说明。
 * 自动推进在这些阶段是「按设计停下等人」，不是卡住也不是慢；
 * 必须把这句话明确说出来，否则界面看上去还在转圈，用户会误判成后台很慢。
 */
export const PAUSE_STAGE_HINTS: Record<string, string> = IS_COMMUNITY_BUILD
  ? { prefill_gate: '请核对平台文案与素材，确认交付包后生成发布说明' }
  : {
      prefill_gate: '请预览各平台的文案和素材，核对后点「确认交付包」',
      safe_fill: '已停在草稿填充前，请在平台面板核对后再继续',
    };

export function describeAdvancePause(stage?: string): string {
  return (stage && PAUSE_STAGE_HINTS[stage]) || '流程已按设计暂停，正在等你确认';
}

export async function autoAdvanceTask(
  taskId: string,
  options?: AdvanceOptions,
): Promise<AdvanceResult> {
  const { mutate, skipPauseFor, recoveryMode = 'auto' } = options ?? {};
  const ownershipProbe =
    options?.operatorOwnership !== undefined
      ? options.operatorOwnership
      : defaultOwnershipProbe;
  const skippable = Array.isArray(skipPauseFor) ? skipPauseFor : skipPauseFor ? [skipPauseFor] : [];
  const recoverCounts = new Map<string, number>();
  let operatorRecoveryUsed = false;
  let backoffMs = INITIAL_BACKOFF_MS;

  for (let step = 0; step < MAX_AUTO_STEPS; step += 1) {
    const view = (await fetcher('/api/tasks/current')) as TaskView | null;
    const task = view?.task;
    if (!task || task.task_id !== taskId) return { outcome: 'gone' };

    const status = task.status;
    const stage = task.current_stage;

    if (TERMINAL_STATUSES.has(status)) return { outcome: 'terminal', stage, status };

    // 每步写动作前确认任务归属：Agent 持有时旧入口只读观察，不得再发 run/recover。
    if (ownershipProbe) {
      let held: OperatorOwnership | null = null;
      try {
        held = await ownershipProbe(taskId);
      } catch {
        // 探测失败不能改变原有推进行为。
        held = null;
      }
      if (held) {
        if (mutate) await mutate();
        return operatorOwnedResult(held, stage, status);
      }
    }

    const needsRecover = RECOVER_STATUSES.has(status);
    const isProtectedRecovery = needsRecover && NO_AUTO_RECOVER_STAGES.has(stage);

    if (isProtectedRecovery && (recoveryMode !== 'operator' || operatorRecoveryUsed)) {
      return {
        outcome: 'needs_operator',
        stage,
        status,
        reason: '该阶段已停止自动恢复，请人工核对平台面板后明确点击重试',
      };
    }

    // 用户明确点击恢复时，允许这一次 /recover 越过 safe_fill 的常规暂停点。
    if (PAUSE_BEFORE_STAGES.has(stage) && !skippable.includes(stage) && !isProtectedRecovery) {
      return { outcome: 'pause', stage, status };
    }

    if (needsRecover) {
      if (isProtectedRecovery) {
        operatorRecoveryUsed = true;
      } else {
        const used = recoverCounts.get(stage) ?? 0;
        if (used >= MAX_AUTO_RECOVER_PER_STAGE) {
          return {
            outcome: 'needs_operator',
            stage,
            status,
            reason: `该阶段已自动重试 ${used} 次，请人工检查后再继续`,
          };
        }
        recoverCounts.set(stage, used + 1);
      }
    }

    const action = needsRecover ? 'recover' : 'run';
    let result: { run?: { status?: string; stage_id?: string } } | null;
    try {
      result = (await fetcher(`/api/tasks/${encodeURIComponent(taskId)}/${action}`, {
        method: 'POST',
        body: JSON.stringify({ max_steps: 1 }),
      })) as { run?: { status?: string; stage_id?: string } } | null;
    } catch (error) {
      if (mutate) await mutate();
      // 统一写入口仲裁：任务已归运营 Agent。绝不再重试，也不再继续循环，
      // 只把 run_id / takeover 交回界面，由用户决定暂停或接管。
      const conflict = operatorConflict(error);
      if (stage === 'media_production' && conflict.code === 'MEDIA_ALIGNMENT_RECOVERY_REQUIRED') {
        return {
          outcome: 'needs_operator', stage, status,
          reason: '本轮旁白与字幕未对齐。请查看素材补缺计划，修复后只补做缺失素材。',
        };
      }
      if (conflict.code === 'TASK_OWNED_BY_OPERATOR') {
        const details = conflict.details as
          | { run_id?: unknown; takeover?: unknown }
          | null
          | undefined;
        const runId = typeof details?.run_id === 'string' ? details.run_id : undefined;
        const takeover =
          typeof details?.takeover === 'string' ? details.takeover : undefined;
        return operatorOwnedResult(
          runId
            ? {
                runId,
                state: 'running',
                takeover: takeover ?? `/api/operator/runs/${runId}/takeover`,
              }
            : null,
          stage,
          status,
        );
      }
      if (isRequestTimeoutError(error)) {
        // 客户端超时只说明"这一步还没跑完"，服务端仍在执行；不能报失败、
        // 不能重发动作，只能等它真正结束后继续。
        const settled = await waitForRunSettle(taskId, mutate);
        if (settled === 'gone') return { outcome: 'gone' };
        continue;
      }
      return { outcome: 'error', stage, status, error };
    }
    if (mutate) await mutate();

    const runStatus = result?.run?.status;
    
    if (!runStatus || !IN_FLIGHT_STATUSES.has(runStatus)) {
      return { outcome: 'pause', stage: result?.run?.stage_id ?? stage, status: runStatus ?? 'unknown' };
    }

    if (runStatus === 'running') {
      // 启动/查询分离：请求只等有界窗口，服务端超窗即回 "running"；
      // 由只读观察接管，绝不重发动作（重复提交会被服务端占位拒绝）。
      const settled = await waitForRunSettle(taskId, mutate);
      if (settled === 'gone') return { outcome: 'gone' };
      continue;
    }

    if (runStatus === 'advanced') {
      backoffMs = INITIAL_BACKOFF_MS;
      await sleep(backoffMs);
    } else {
      await sleep(backoffMs);
      backoffMs = Math.min(backoffMs * 2, MAX_BACKOFF_MS);
    }
  }
  return { outcome: 'max' };
}
