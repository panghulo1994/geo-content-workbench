import { appUrl } from './appUrl';

export class ApiError extends Error {
  constructor(message: string, public status: number, public info: unknown) {
    super(message);
  }
}

// 请求超时：默认 60 秒，长动作按端点单独放宽。
//
// 2026-09-17 事故（任务 a1a2794f）：本函数原来既无 timeout 也无 AbortSignal，
// 而首评执行台的按钮禁用条件 globalActionBusy 是 6 个本地 state 或起来、
// 只在各自 finally 里复位 ⇒ 任何一次请求永不 settle，finally 就永不执行，
// 整块面板（含每张卡的重新执行/验证回读/跳过/标记手动完成）全部永久禁用，
// 只能刷新页面。当晚实测：本机零子进程、出站通道空闲，纯属前端状态残留。
//
// **不变量：客户端预算必须严格大于服务端预算。** 客户端先 abort 的后果不是
// "省时间"，而是把正在正常执行的动作显示成失败，诱导用户重复点击 ——
// 对 GEO 执行模型查询这类动作等于二次外部提交（烧账号额度、触发风控），
// `geo_gateway.py:287-294` 的注释原话就是
// "a timeout must never cause a second external submission"。
// 下面每一条都注明服务端依据，改动时必须同步核对依据。
export const DEFAULT_TIMEOUT_MS = 60_000;
export const TIMEOUT_OVERRIDES: ReadonlyArray<readonly [RegExp, number]> = [
  // 每步一次 run/recover（advance.ts 用 max_steps:1 驱动）；单步最坏时长为
  // 模型降级链各档预算之和（rev48 起：主档 300s + MiMo 600s + MiMo 600s +
  // DeepSeek 900s = 2400s）+ 阶段开销余量。客户端预算必须严格大于服务端，
  // 不得让客户端先 abort 把仍在执行的步骤显示成失败。
  [/\/api\/tasks\/[^/]+\/(?:run|recover)$/, 2_700_000],
  // GEO 执行/恢复模型查询：网关显式 720s（geo_gateway.py:294）
  [/\/api\/geo\/jobs\/[^/]+\/(?:execute|resume)-model-query$/, 780_000],
  // 模型连通性测试：探活是单档单 deadline（重试共享预算），
  // profile.timeout_seconds ≤900（api.py:485）+ 建连与排队余量。
  [/\/api\/settings\/models\/[^/]+\/test$/, 1_000_000],
  // 知识库 AI 解析/入库/重建索引：调 LLM 或全量重建，无服务端超时
  [/\/api\/kb\/(?:analyze|process)\/[^/]+$/, 600_000],
  [/\/api\/kb\/(?:reindex|confirm-all)$/, 600_000],
  [/\/api\/kb\/confirm\/[^/]+$/, 300_000],
  // 数据系统同步动作：云端代理写死 240s（outbound_data.py:547）
  [/\/api\/data\/(?:action\/(?:all|analyze|login|report)|monitor\/run-now)$/, 300_000],
  [/\/api\/data\/operation-expert\/ask$/, 300_000],
  // 单平台重试：recover_task(max_steps=20) 会串起 preflight/probe/fill 多次派发，
  // fill_draft 单次 420s（outbound_adapter ACTION_TIMEOUT_SECONDS）+ 首评 330s
  [/\/api\/tasks\/[^/]+\/first-comment\/(?:retry|verify-readback)$/, 900_000],
  [/\/api\/tasks\/[^/]+\/platform-fill\/retry$/, 900_000],
  // 拉起专用浏览器：BROWSER_START_TIMEOUT=60 + 派发默认 120s
  [/\/api\/studio\/browser\/ensure$/, 180_000],
  // 其余 GEO 写动作：GeoClient 读超时 60s（geo_client.py:106），客户端必须更宽
  [/\/api\/geo\/.*\/(?:keyword-expands|expand-titles|question-clusters|analyze-attribution|ai-confirm|citation-topic-proposal|launch-login|check-status)$/, 120_000],
  // 行业基线创建/执行、知识库对话与测试、门禁裁决与运营动作
  [/\/api\/geo\/.*\/industry-baselines(?:\/|$)/, 180_000],
  [/\/api\/kb\/(?:chat|llm\/test)$/, 180_000],
  [/\/api\/tasks\/[^/]+\/gates\/[^/]+\/decide$/, 180_000],
  [/\/api\/operator\//, 180_000],
];

export const resolveTimeoutMs = (url: string): number => {
  const path = url.split('?')[0];
  for (const [pattern, ms] of TIMEOUT_OVERRIDES) {
    if (pattern.test(path)) return ms;
  }
  return DEFAULT_TIMEOUT_MS;
};

/**
 * 客户端预算先到（请求被 abort）——不代表服务端失败，只代表"还在执行"。
 * 调用方应转入观察模式，不得把它当成失败或重新发起动作。
 */
export const isRequestTimeoutError = (error: unknown): boolean => {
  if (!(error instanceof ApiError)) return false;
  const info = error.info as { error?: { code?: string } } | null | undefined;
  return error.status === 0 && info?.error?.code === 'REQUEST_TIMEOUT';
};

/** Own the deadline until consumption finishes, then dispose all request resources.
 * Consumers must finish reading inside this callback; never return a live Response/reader.
 */
export async function withRequest<T>(
  url: string,
  init: RequestInit | undefined,
  consume: (response: Response, signal: AbortSignal) => Promise<T>,
): Promise<T> {
  const headers = new Headers(init?.headers);
  // The browser owns the multipart boundary, even if a caller supplied JSON headers.
  if (init?.body instanceof FormData) headers.delete('Content-Type');
  else if (!headers.has('Content-Type')) headers.set('Content-Type', 'application/json');
  const controller = new AbortController();
  const { signal } = controller;
  const callerSignal = init?.signal;
  const timeoutMs = resolveTimeoutMs(url);
  const cancelFromCaller = () => controller.abort(callerSignal?.reason);
  callerSignal?.addEventListener('abort', cancelFromCaller, { once: true });
  if (callerSignal?.aborted) cancelFromCaller();
  const timer = setTimeout(() => controller.abort(new ApiError(
    `请求超时（已等待 ${Math.round(timeoutMs / 1000)} 秒），后台可能仍在执行，请刷新后核对实际状态，勿重复提交`,
    0,
    { error: { code: 'REQUEST_TIMEOUT', timeout_ms: timeoutMs } },
  )), timeoutMs);

  let response: Response | undefined;
  let rejectAbort: () => void = () => {};
  const aborted = new Promise<never>((_, reject) => {
    rejectAbort = () => reject(signal.reason);
    signal.addEventListener('abort', rejectAbort, { once: true });
    if (signal.aborted) rejectAbort();
  });
  try {
    const operation = async () => {
      signal.throwIfAborted();
      response = await fetch(appUrl(url), { ...init, credentials: 'same-origin', headers, signal });
      if (signal.aborted && response.body && !response.body.locked) {
        void response.body.cancel().catch(() => {});
      }
      signal.throwIfAborted();
      if (!response.ok) {
        let info;
        try {
          info = await response.json();
        } catch {
          signal.throwIfAborted();
          info = { error: { message: response.statusText } };
        }
        throw new ApiError(
          info?.error?.message || (typeof info?.detail === 'string' && info.detail) || '请求失败',
          response.status,
          info,
        );
      }
      const result = await consume(response, signal);
      signal.throwIfAborted();
      return result;
    };
    return await Promise.race([operation(), aborted]);
  } catch (error) {
    if (signal.aborted) throw signal.reason;
    throw error;
  } finally {
    clearTimeout(timer);
    callerSignal?.removeEventListener('abort', cancelFromCaller);
    signal.removeEventListener('abort', rejectAbort);
    // Also cancel unread bodies on consumer errors or early completion (e.g. SSE DONE).
    controller.abort();
    if (response?.body && !response.body.locked) void response.body.cancel().catch(() => {});
  }
}

export const requestJson = (url: string, init?: RequestInit) => withRequest(
  url,
  init,
  async (response) => response.status === 204 ? null : response.json(),
);
