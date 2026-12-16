import type { StageRun, TaskView } from '../api/types';
import { IS_COMMUNITY_BUILD } from '../buildVariant';

/**
 * 运行状态判定。
 *
 * 背景：过去 RunStatus 只在 `task.status === 'running'` 时渲染，其余一律 return null。
 * 于是「在等你」「后台停摆了」「上一步没跑完」三种完全不同的处境，
 * 界面表现完全一样——什么都没有，只能靠猜。
 *
 * 判定依据全部来自后端已经下发的 `stage_runs`：
 * 在跑的阶段是 `status='running'` 且带一个未过期的租约（`lease_expires_at`），
 * 这是「后台确实在干活」的权威证据，比 `task.status` 可靠。
 */

export type RunStateKind =
  | 'running'
  | 'idle'
  | 'waiting'
  | 'attention'
  | 'lease_expired'
  | 'stalled'
  | 'terminal';

export type StageBaseline = { median: number; p90: number };

export type RunState = {
  kind: RunStateKind;
  /** 正在执行或刚停在的阶段 */
  stageId?: string;
  /** 计时起点（ISO 串）。运行取执行记录，等待门禁取 opened_at。 */
  since?: string;
  /** 该阶段的历史耗时基线，秒 */
  baseline?: StageBaseline;
  /** 已耗时是否超过 p90 —— 「比平时慢」的判定 */
  slow: boolean;
  /** 一句话说清现在是什么处境 */
  hint: string;
  /** 是否该给一颗「继续推进」按钮 */
  offerContinue: boolean;
};

/**
 * 各阶段历史耗时基线（秒）。
 * 按 V2 视频/九平台现行合同重算（media_production 去掉 <120s 的跳过/复用样本）。
 * 用途只有一个：把「已经跑了 22 分钟」翻译成「这一步通常约 20 分钟」，
 * 而不是拿旧版封面秒出的 108 秒误报「比平时慢」。
 */
export const STAGE_DURATION_BASELINE: Record<string, StageBaseline> = {
  intake: { median: 25, p90: 35 },
  topic_research: { median: 30, p90: 44 },
  topic_gate: { median: 1, p90: 2 },
  fact_check: { median: 19, p90: 23 },
  fact_gate: { median: 1, p90: 2 },
  outline: { median: 18, p90: 45 },
  outline_gate: { median: 1, p90: 2 },
  draft: { median: 24, p90: 38 },
  draft_gate: { median: 1, p90: 2 },
  platform_adaptation: { median: 30, p90: 42 },
  copy_review: { median: 12, p90: 15 },
  media_production: { median: 1229, p90: 1451 },
  media_review: { median: 8, p90: 9 },
  prefill_gate: { median: 1, p90: 2 },
  data_review: { median: 14, p90: 18 },
  ...(!IS_COMMUNITY_BUILD
    ? {
        safe_fill: { median: 498, p90: 580 },
        fill_verify: { median: 9, p90: 12 },
        first_comment_fill: { median: 199, p90: 415 },
      }
    : {}),
};

/**
 * 这些阶段由模型直接生成产物，2026-09-11 的静态基线取自换 MiMo 之前的链路：
 * 2026-10-16 22:53Z revision 53 把全局默认与 8 个岗位全换成 mimo-v2.6-pro
 * （先长思考再吐大 JSON），实测同阶段 147~373 秒而基线 p90 只有 44 秒
 * （见 runtime/audits/topic-latency-20261018/）。样本不可比 ⇒ 这些阶段
 * 不再用旧基线判「比平时慢」、也不再展示「通常 X」，直到按现行链路重算。
 * 原数值保留在 STAGE_DURATION_BASELINE 备查；媒体/填充类阶段的耗时与
 * 模型链路无关（有各自独立样本），继续使用各自基线。
 */
export const STALE_MODEL_BASELINE_STAGES: ReadonlySet<string> = new Set([
  'intake',
  'topic_research',
  'fact_check',
  'outline',
  'draft',
  'platform_adaptation',
  'copy_review',
  'media_review',
  'data_review',
]);

/** 只返回仍可信任的阶段基线；过期的模型链路基线返回 undefined。 */
export function trustedStageBaseline(stageId?: string): StageBaseline | undefined {
  if (!stageId || STALE_MODEL_BASELINE_STAGES.has(stageId)) return undefined;
  return STAGE_DURATION_BASELINE[stageId];
}

/** 超过这么久没有任何后台动作，就认定为停摆而不是「正在推进下一步」。 */
export const STALLED_AFTER_MS = 60_000;

const TERMINAL_STATUSES = new Set(['completed', 'cancelled']);
const WAITING_STATUSES = new Set(['waiting_human', 'waiting_input']);
const ATTENTION_STATUSES = new Set(['blocked', 'needs_revision']);

function parseTime(value: string | null | undefined): number | null {
  if (!value) return null;
  const ms = new Date(value).getTime();
  return Number.isNaN(ms) ? null : ms;
}

/**
 * 只从当前阶段、当前执行轮次中选取证据。
 *
 * 后端记录会保留历史轮次，且返回顺序不应被视为新鲜度证据。
 * 因此先做 scope 隔离，再按尝试次数和启动时间选最新一条。
 */
export function selectCurrentStageRunEvidence(taskView: TaskView): StageRun | undefined {
  const task = taskView.task;
  const runs = taskView.stage_runs;
  if (!task || !Array.isArray(runs)) return undefined;

  return runs
    .filter(
      (run): run is StageRun =>
        Boolean(run) &&
        run.stage_id === task.current_stage &&
        (run.task_execution_epoch ?? run.execution_epoch) === task.execution_epoch,
    )
    .reduce<StageRun | undefined>((latest, candidate) => {
      if (!latest) return candidate;
      const latestEpoch = latest.execution_epoch ?? -1;
      const candidateEpoch = candidate.execution_epoch ?? -1;
      if (candidateEpoch !== latestEpoch) {
        return candidateEpoch > latestEpoch ? candidate : latest;
      }
      const latestAttempt = latest.attempt_number ?? -1;
      const candidateAttempt = candidate.attempt_number ?? -1;
      if (candidateAttempt !== latestAttempt) {
        return candidateAttempt > latestAttempt ? candidate : latest;
      }
      const latestStartedAt = parseTime(latest.started_at) ?? Number.NEGATIVE_INFINITY;
      const candidateStartedAt = parseTime(candidate.started_at) ?? Number.NEGATIVE_INFINITY;
      if (candidateStartedAt !== latestStartedAt) {
        return candidateStartedAt > latestStartedAt ? candidate : latest;
      }
      return candidate.stage_run_id > latest.stage_run_id ? candidate : latest;
    }, undefined);
}

/** 只有当前 scope 的最新证据仍是 running，才可称为「正在跑」。 */
export function findActiveStageRun(taskView: TaskView): StageRun | undefined {
  const evidence = selectCurrentStageRunEvidence(taskView);
  return evidence?.status === 'running' ? evidence : undefined;
}

/** 当前 scope 的真实开放门禁；历史轮次和已解决门禁不参与判定。 */
export function selectCurrentOpenGates(taskView: TaskView) {
  const task = taskView.task;
  if (!task) return [];
  return (taskView.open_gates || []).filter(
    (gate) =>
      gate.stage_id === task.current_stage &&
      gate.execution_epoch === task.execution_epoch &&
      (gate.status === undefined || gate.status === 'open'),
  );
}

/** 初稿明确因缺证阻断时不能 recover，须经人工确认退回事实核查。 */
export function isDraftEvidenceBlocked(task: TaskView['task'], errors: TaskView['errors']): boolean {
  const latestError = errors?.[errors.length - 1];
  return task?.status === 'blocked' &&
    task.current_stage === 'draft' &&
    latestError?.stage_id === task.current_stage &&
    latestError.code === 'OUTPUT_DECLARED_BLOCKED' &&
    latestError.retryable === false;
}

export function resolveRunState(
  taskView: TaskView,
  options?: { now?: number; stalledAfterMs?: number },
): RunState {
  const now = options?.now ?? Date.now();
  const stalledAfterMs = options?.stalledAfterMs ?? STALLED_AFTER_MS;
  const task = taskView.task;

  if (!task) {
    return { kind: 'terminal', slow: false, hint: '暂无进行中的任务', offerContinue: false };
  }

  const stageId = task.current_stage;
  const baseline = trustedStageBaseline(stageId);

  if (TERMINAL_STATUSES.has(task.status)) {
    return {
      kind: 'terminal',
      stageId,
      slow: false,
      hint: task.status === 'completed' ? '任务已完成' : '任务已取消',
      offerContinue: false,
    };
  }

  // ── 1. 后台是否真的在干活：以 stage_run 的租约为准 ──
  const currentEvidence = selectCurrentStageRunEvidence(taskView);
  const currentOpenGates = selectCurrentOpenGates(taskView);
  const activeRun = currentEvidence?.status === 'running' ? currentEvidence : undefined;
  if (currentEvidence?.status === 'in_doubt') {
    return {
      kind: 'attention',
      stageId,
      since: currentEvidence.started_at || task.updated_at,
      baseline,
      slow: false,
      hint: '本次执行结果待核验，需要人工关注',
      offerContinue: false,
    };
  }
  if (activeRun) {
    const startedAt = activeRun.started_at || undefined;
    if (
      currentOpenGates.length > 0 ||
      WAITING_STATUSES.has(task.status) ||
      ATTENTION_STATUSES.has(task.status)
    ) {
      return {
        kind: 'attention',
        stageId,
        since: startedAt,
        baseline,
        slow: false,
        hint: '同时出现执行中与暂停证据，状态冲突，停止推断',
        offerContinue: false,
      };
    }
    const leaseExpiresAt = parseTime(activeRun.lease_expires_at);
    if (leaseExpiresAt === null || leaseExpiresAt <= now) {
      return {
        kind: 'lease_expired',
        stageId: activeRun.stage_id || stageId,
        since: startedAt,
        baseline,
        slow: false,
        hint: '上一步没跑完就中断了（后端可能被重启或杀掉过），需要重跑这一步',
        offerContinue: true,
      };
    }
    const startedMs = parseTime(startedAt);
    const elapsedSeconds = startedMs === null ? 0 : Math.floor((now - startedMs) / 1000);
    const runBaseline = trustedStageBaseline(activeRun.stage_id) || baseline;
    return {
      kind: 'running',
      stageId: activeRun.stage_id || stageId,
      since: startedAt,
      baseline: runBaseline,
      slow: Boolean(runBaseline && elapsedSeconds > runBaseline.p90),
      hint: '后台仍在执行，可以离开页面后返回查看',
      offerContinue: false,
    };
  }
  if (isDraftEvidenceBlocked(task, taskView.errors) && currentOpenGates.length === 0) {
    return {
      kind: 'attention',
      stageId,
      since: currentEvidence?.finished_at || currentEvidence?.started_at || task.updated_at,
      baseline,
      slow: false,
      hint: '初稿缺少已核实的证据，不能直接继续；请退回事实核查补证。',
      offerContinue: false,
    };
  }
  if (
    currentEvidence &&
    (currentEvidence.status === 'failed' ||
      currentEvidence.status === 'blocked' ||
      currentEvidence.status === 'expired')
  ) {
    return {
      kind: 'attention',
      stageId,
      since: currentEvidence.finished_at || currentEvidence.started_at || task.updated_at,
      baseline,
      slow: false,
      hint:
        currentEvidence.status === 'expired'
          ? '本次阶段执行已过期，需要人工关注'
          : '本次阶段执行未成功，请核对阻断信息',
      // 只要当前阶段最新证据是失败/阻断/过期，就该给一颗「继续推进」：
      // 唯一例外是"正在等人"（有本阶段开放门禁或 waiting_*），那时人该先做决定。
      offerContinue:
        currentOpenGates.length === 0 && !WAITING_STATUSES.has(task.status),
    };
  }

  // ── 2. 在等人 ──
  const hasOpenPrefillGate = currentOpenGates.some((gate) => gate.stage_id === 'prefill_gate');
  if (currentOpenGates.length > 0) {
    const openedAt = currentOpenGates
      .map((gate) => gate.opened_at)
      .filter((value): value is string => parseTime(value) !== null)
      .sort((a, b) => Date.parse(a) - Date.parse(b))[0];
    return {
      kind: 'waiting',
      stageId,
      since: openedAt,
      baseline,
      slow: false,
      hint: hasOpenPrefillGate
        ? IS_COMMUNITY_BUILD
          ? '内容已生成完，等你确认平台交付包'
          : '内容已生成完，等你在下方预览板点「确认交付包」'
        : '等你在下方门禁卡片上做确认',
      offerContinue: false,
    };
  }
  if (WAITING_STATUSES.has(task.status)) {
    return {
      kind: 'waiting',
      stageId,
      since: task.updated_at,
      baseline,
      slow: false,
      hint: task.status === 'waiting_input' ? '等你补充资料' : '等你确认',
      offerContinue: false,
    };
  }
  if (stageId === 'prefill_gate') {
    return {
      kind: 'waiting',
      stageId,
      since: task.updated_at,
      baseline,
      slow: false,
      hint: IS_COMMUNITY_BUILD
        ? '内容已生成完，等你确认平台交付包'
        : '内容已生成完，等你在下方预览板点「确认交付包」',
      offerContinue: false,
    };
  }

  // ── 3. 被阻断，底部有专门的恢复卡 ──
  if (ATTENTION_STATUSES.has(task.status)) {
    const errors = taskView.errors;
    const latestError = errors?.[errors.length - 1];
    const blockedByOtherStage =
      task.status === 'blocked' &&
      Boolean(latestError?.stage_id) &&
      latestError?.stage_id !== task.current_stage;
    return {
      kind: 'attention',
      stageId,
      since: task.updated_at,
      baseline,
      slow: false,
      hint: '这一步被拦下了，请看下方的处理卡片',
      offerContinue: !blockedByOtherStage,
    };
  }

  // ── 4. 既没在跑、也没在等：短时间算推进间隙，超时就是停摆 ──
  const updatedAt = parseTime(task.updated_at);
  if (updatedAt !== null && now - updatedAt > stalledAfterMs) {
    return {
      kind: 'stalled',
      stageId,
      since: task.updated_at,
      baseline,
      slow: false,
      hint: '后台没有在跑，也没有在等你——推进可能断了（关过标签页、电脑休眠都会这样）',
      offerContinue: true,
    };
  }
  return {
    kind: 'idle',
    stageId,
    since: task.updated_at,
    baseline,
    slow: false,
    hint: '当前没有有效执行租约，等待下一步状态更新',
    offerContinue: true,
  };
}

export function formatElapsed(totalSeconds: number): string {
  if (!Number.isFinite(totalSeconds) || totalSeconds < 0) return '刚刚';
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  if (minutes <= 0) return `${seconds} 秒`;
  return `${minutes} 分 ${seconds.toString().padStart(2, '0')} 秒`;
}
