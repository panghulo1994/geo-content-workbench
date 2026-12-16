import type { TaskView } from '../api/types';

type FetchJson = (url: string, init?: RequestInit) => Promise<unknown>;

type TaskMutationResponse = {
  view?: TaskView;
};

export type ManualPublishedWorkInput = {
  workUrl: string;
  publishedAt?: string;
  workId?: string;
};

export type ManualPublishedWork = {
  work_url: string;
  published_at?: string;
  work_id?: string;
};

export type ManualSelfReviewStatus = '' | 'posted_manually' | 'not_posted';

export function buildManualSelfReviewResults(
  targetPlatforms: string[],
  input: Record<string, ManualSelfReviewStatus>,
): { platform_results: Record<string, { status: Exclude<ManualSelfReviewStatus, ''> }> } {
  if (!Array.isArray(targetPlatforms) || targetPlatforms.length === 0) {
    throw new Error('任务缺少目标平台，无法登记自评结果');
  }
  const platformResults: Record<string, { status: 'posted_manually' | 'not_posted' }> = {};
  for (const platform of targetPlatforms) {
    const status = input[platform];
    if (status !== 'posted_manually' && status !== 'not_posted') {
      throw new Error(`请登记${platform}的自评状态`);
    }
    platformResults[platform] = { status };
  }
  return { platform_results: platformResults };
}

export function buildManualPublishedWorks(
  targetPlatforms: string[],
  input: Record<string, ManualPublishedWorkInput>,
): Record<string, ManualPublishedWork> {
  if (!Array.isArray(targetPlatforms) || targetPlatforms.length === 0) {
    throw new Error('任务缺少目标平台，无法登记发布作品');
  }
  const works: Record<string, ManualPublishedWork> = {};
  for (const platform of targetPlatforms) {
    const item = input[platform];
    if (!item?.workUrl?.trim()) {
      throw new Error(`请填写${platform}的公开作品链接`);
    }
    let url: URL;
    try {
      url = new URL(item.workUrl.trim());
    } catch {
      throw new Error(`${platform}作品链接格式无效`);
    }
    if (!['http:', 'https:'].includes(url.protocol) || !url.hostname || url.username || url.password || url.hash) {
      throw new Error(`${platform}作品链接必须是公开的 HTTP(S) 地址，且不能含账号凭据或片段`);
    }
    const sensitiveQuery = [...url.searchParams.keys()].some((key) => {
      const normalized = key.toLowerCase().replace(/[^a-z0-9]/g, '');
      return ['apikey', 'auth', 'authorization', 'cookie', 'credential', 'credentials', 'key', 'password', 'passwd', 'pwd', 'secret', 'session', 'signature', 'sig', 'token'].some((part) =>
        normalized === part || (part !== 'key' && normalized.endsWith(part)),
      );
    });
    if (sensitiveQuery) throw new Error(`${platform}作品链接不能包含凭据参数`);
    const record: ManualPublishedWork = { work_url: url.toString() };
    if (item.publishedAt?.trim()) {
      const date = new Date(item.publishedAt);
      if (Number.isNaN(date.getTime())) {
        throw new Error(`${platform}发布时间无效`);
      }
      record.published_at = date.toISOString();
    }
    if (item.workId?.trim()) record.work_id = item.workId.trim();
    works[platform] = record;
  }
  return works;
}

// 本文件由测试装载器按单文件编译加载（data: URL），不能依赖跨文件运行时 import，
// 因此有界等待内联在此；prefillConfirmation.ts 内有同构副本。
async function waitForGate(
  taskId: string,
  stageId: string,
  fetchJson: FetchJson,
  timeoutMs = 120_000,
  pollMs = 5_000,
): Promise<TaskView | null> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const { promise, resolve } = Promise.withResolvers<void>();
    setTimeout(resolve, pollMs);
    await promise;
    const view = (await fetchJson('/api/tasks/current')) as TaskView | null;
    if (!view?.task || view.task.task_id !== taskId) return null;
    if (view.open_gates?.some((gate) => gate.stage_id === stageId)) return view;
  }
  return null;
}

export type PublishConfirmationStepState =
  | { status: 'pending' }
  | { status: 'confirmed' }
  | { status: 'failed' }
  | { status: 'uncertain'; error: string };

export type PublishConfirmationProgress = {
  /** 首步 skip-and-advance：人工发布证据已受理、任务进入发布确认门禁。 */
  skipAndAdvance: PublishConfirmationStepState;
  /** 推进 run：只读等待门禁出现，绝不重发。 */
  runGateObserved: PublishConfirmationStepState;
  /** 门禁 decision：真正的发布确认，决定发布责任归属。 */
  gateDecision: PublishConfirmationStepState;
};

export function initialPublishConfirmationProgress(): PublishConfirmationProgress {
  return {
    skipAndAdvance: { status: 'pending' },
    runGateObserved: { status: 'pending' },
    gateDecision: { status: 'pending' },
  };
}

/**
 * 首步 skip-and-advance 只做一次。5xx/超时/断网不能证明未受理：
 * 成功可能是服务端已受理但回包丢失，此时重发第二条同类 POST 可能再产生
 * 一次人工发布确认。未知结果必须转未决并只读核对，
 * 由调用方锁定界面、禁止重发。
 */
function publishStepStatusOf(error: unknown): number | null {
  if (!error || typeof error !== 'object') return null;
  if (!('status' in error)) return null;
  const status = error.status;
  return typeof status === 'number' ? status : null;
}

export function classifyPublishStepError(error: unknown): 'uncertain' | 'failed' {
  const status = publishStepStatusOf(error);
  if (status === null) return 'uncertain';
  // 4xx 是确定业务拒绝；其余（0/超时/5xx）一律按未知处理。
  return status >= 400 && status < 500 ? 'failed' : 'uncertain';
}

export async function readPublishConfirmationState(
  taskId: string,
  fetchJson: FetchJson,
): Promise<PublishConfirmationProgress> {
  const progress = initialPublishConfirmationProgress();
  const encodedTaskId = encodeURIComponent(taskId);
  const view = (await fetchJson(`/api/tasks/${encodedTaskId}`)) as TaskView | null;
  return reconcilePublishConfirmationProgress(progress, view, taskId);
}

/**
 * 发布确认只读核对：在当前任务视图里找确定受理证据。
 * 只有任务已进入 manual_publish_gate（阶段或 open_gate）时才判首步已受理；
 * 打开的门禁证明 run 已推进到位。门禁决定不在 TaskView 下发时
 * 不推断 decision 已完成——保持 confirmed 的只有可观测到的步骤。
 */
export function reconcilePublishConfirmationProgress(
  progress: PublishConfirmationProgress,
  view: TaskView | null,
  taskId: string,
): PublishConfirmationProgress {
  const next: PublishConfirmationProgress = {
    skipAndAdvance: { ...progress.skipAndAdvance },
    runGateObserved: { ...progress.runGateObserved },
    gateDecision: { ...progress.gateDecision },
  };
  if (!view?.task || view.task.task_id !== taskId) return next;
  const openGate = view.open_gates?.find(
    (candidate) => candidate.stage_id === 'manual_publish_gate',
  );
  const atPublishGate = view.task.current_stage === 'manual_publish_gate';
  if (atPublishGate || openGate) {
    next.skipAndAdvance = { status: 'confirmed' };
  }
  if (openGate) {
    next.runGateObserved = { status: 'confirmed' };
  }
  return next;
}

export async function confirmPublishedAndOpenFirstComment(
  taskId: string,
  fetchJson: FetchJson,
  evidence: string,
  publishedWorks?: Record<string, ManualPublishedWork>,
  onProgress?: (progress: PublishConfirmationProgress) => void,
): Promise<TaskView> {
  if (!evidence.trim()) {
    throw new Error('请填写人工发布证据');
  }
  const encodedTaskId = encodeURIComponent(taskId);
  const progress = initialPublishConfirmationProgress();
  const emit = (patch: Partial<PublishConfirmationProgress>) => {
    Object.assign(progress, patch);
    onProgress?.({
      skipAndAdvance: { ...progress.skipAndAdvance },
      runGateObserved: { ...progress.runGateObserved },
      gateDecision: { ...progress.gateDecision },
    });
  };
  try {
    await fetchJson(`/api/tasks/${encodedTaskId}/platform-fill/skip-and-advance`, {
      method: 'POST',
      body: JSON.stringify({ evidence }),
    });
  } catch (error: unknown) {
    // 首步未知：绝不由调用方自动重发。调用方必须转未决并只读核对。
    const outcome = classifyPublishStepError(error);
    if (outcome === 'uncertain') {
      const detail = error instanceof Error ? error.message : '首步结果未知';
      emit({ skipAndAdvance: { status: 'uncertain', error: detail } });
    } else {
      emit({ skipAndAdvance: { status: 'failed' } });
    }
    throw error;
  }
  emit({ skipAndAdvance: { status: 'confirmed' } });

  const opened = (await fetchJson(`/api/tasks/${encodedTaskId}/run`, {
    method: 'POST',
    body: JSON.stringify({ max_steps: 1 }),
  })) as TaskMutationResponse;
  const findGate = (view?: TaskView) =>
    view?.open_gates?.find((candidate) => candidate.stage_id === 'manual_publish_gate');
  let gate = findGate(opened.view);
  if (!gate) {
    // 任务可能仍在执行上一步（服务端拒绝重复启动或本次请求先于执行返回），
    // 只读等待门禁出现，绝不重发 run。
    gate = findGate(
      (await waitForGate(taskId, 'manual_publish_gate', fetchJson)) ?? undefined,
    );
  }
  if (!gate) {
    emit({ runGateObserved: { status: 'failed' } });
    throw new Error('未能打开发布确认门禁');
  }
  emit({ runGateObserved: { status: 'confirmed' } });

  const decided = (await fetchJson(
    `/api/tasks/${encodedTaskId}/gates/${encodeURIComponent(gate.gate_instance_id)}/decisions`,
    {
      method: 'POST',
      body: JSON.stringify({
        decision: 'confirm_manual_action',
        confirmation_mode: 'manual',
        evidence: [evidence],
        ...(publishedWorks ? { approved_content: { published_works: publishedWorks } } : {}),
      }),
    },
  )) as TaskMutationResponse;
  if (!decided.view) {
    emit({ gateDecision: { status: 'failed' } });
    throw new Error('发布确认未返回最新任务状态');
  }
  emit({ gateDecision: { status: 'confirmed' } });
  return decided.view;
}
