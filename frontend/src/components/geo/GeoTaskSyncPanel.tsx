import { useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  Link2,
  RefreshCw,
  RotateCcw,
  Send,
  UploadCloud,
} from 'lucide-react';
import { fetcher, useTasks } from '../../api/fetcher';
import {
  bindGeoTask,
  dispatchGeoSyncEvent,
  enqueueGeoTaskSync,
  requeueGeoSyncEvent,
  useGeoTaskSync,
} from '../../api/geoSync';
import {
  buildGeoSyncActionTarget,
  canRequeueGeoSync,
  geoSyncBindingSummary,
  geoSyncDeadGuidance,
  geoSyncDispatchConfirmation,
  geoSyncEnqueueConfirmation,
  geoSyncEventCountLabel,
  geoSyncStatusLabel,
  findEarliestBlockingGeoSyncEvent,
  nextGeoSyncAction,
  orderGeoSyncEvents,
  selectLatestDispatchableGeoSyncEvent,
} from '../../api/geoSyncState';
import { useConfirm } from '../ui/ConfirmProvider';
import type { GeoRemoteAuditStatus, GeoSyncEvent } from '../../api/types';
import { useGeoProject } from './GeoProjectContext';

const actionButtonClass = 'inline-flex items-center justify-center gap-1.5 rounded-lg bg-brand-teal px-3 py-2 text-[12px] font-semibold text-white disabled:cursor-not-allowed disabled:opacity-40';
const secondaryButtonClass = 'inline-flex items-center justify-center gap-1.5 rounded-lg border border-brand-ink/10 px-3 py-2 text-[12px] font-medium text-brand-secondary disabled:cursor-not-allowed disabled:opacity-40';

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : '请求失败，后台没有返回可读错误';
}

function formatTime(value: string | null | undefined): string {
  if (!value) return '—';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString('zh-CN', { hour12: false });
}

function statusClass(status: GeoSyncEvent['status']): string {
  if (status === 'delivered') return 'bg-emerald-50 text-emerald-700';
  if (status === 'in_doubt' || status === 'dead') return 'bg-rose-50 text-rose-700';
  if (status === 'retry_wait') return 'bg-amber-50 text-amber-700';
  return 'bg-brand-canvas text-brand-secondary';
}

function remoteStatusLabel(status: GeoRemoteAuditStatus): string {
  const labels: Record<GeoRemoteAuditStatus, string> = {
    not_bound: '本地尚未绑定',
    pending_remote: '等待远端确认',
    unavailable: '远端审计不可用',
    mismatch: '双端状态不一致',
    confirmed: '双端已确认',
  };
  return labels[status];
}

function formatReceiptCount(value: number | undefined): string {
  return value === undefined ? '未返回' : String(value);
}

function formatRecordIds(value: number[] | undefined): string {
  if (value === undefined) return '未返回';
  if (value.length === 0) return '无';
  return value.map((recordId) => `#${recordId}`).join('、');
}

export default function GeoTaskSyncPanel() {
  const taskQuery = useTasks();
  const task = taskQuery.data?.task ?? null;
  const taskId = task?.task_id ?? null;
  const taskRevision = task?.revision ?? null;
  const { selectedProjectId, selectedProject } = useGeoProject();
  const syncQuery = useGeoTaskSync(taskId);
  const binding = syncQuery.data?.binding ?? null;
  const events = syncQuery.data?.events;
  const remote = syncQuery.data?.remote ?? null;
  // data 为空有两种原因：还在飞（这个端点要 4~5 秒）或请求失败。两种都不等于"未绑定"。
  const syncLoaded = Boolean(syncQuery.data);
  const orderedEvents = useMemo(
    () => orderGeoSyncEvents(events ?? []),
    [events],
  );
  const remoteBinding = taskId && remote?.binding?.source_task_id === taskId
    ? remote.binding
    : null;
  const remoteInbox = useMemo(
    () => [...(remote?.inbox ?? [])]
      .filter((item) => item.source_task_id === taskId)
      .sort((left, right) => (
        right.received_at.localeCompare(left.received_at)
        || right.source_revision - left.source_revision
        || right.message_id.localeCompare(left.message_id)
      )),
    [remote?.inbox, taskId],
  );
  const confirm = useConfirm();
  const latestRemoteInbox = remoteInbox[0] ?? null;
  const latestEvent = orderedEvents[0] ?? null;
  const [busy, setBusy] = useState('');
  const [notice, setNotice] = useState<{ kind: 'info' | 'error'; text: string } | null>(null);
  const [supplementUrl, setSupplementUrl] = useState('');
  const [supplementEvidence, setSupplementEvidence] = useState('');
  const [supplementPublishedAt, setSupplementPublishedAt] = useState('');
  const [extPlatform, setExtPlatform] = useState<'douyin' | 'kuaishou' | 'shipinhao' | 'bilibili'>('douyin');
  const [extUrl, setExtUrl] = useState('');
  const [extTitle, setExtTitle] = useState('');
  const approved = taskQuery.data?.active_artifacts?.filter((item) => item.artifact_type === 'approved_delivery_package').slice(-1)[0];
  const confirmation = taskQuery.data?.active_artifacts?.filter((item) => item.artifact_type === 'manual_publish_confirmation').slice(-1)[0];
  const supplement = taskQuery.data?.active_artifacts?.find((item) => item.artifact_type === 'published_work_supplement');
  const externalWorksArtifact = taskQuery.data?.active_artifacts?.find((item) => item.artifact_type === 'external_published_works');
  const externalWorksMap = (
    (externalWorksArtifact?.content as { works?: Record<string, { work_url?: string; title?: string }> } | undefined)?.works
  ) ?? {};
  const confirmationContent = confirmation?.content as { confirmed?: boolean; published_works?: Record<string, unknown> } | undefined;
  const approvedContent = approved?.content as { status?: string; platform_versions?: Record<string, unknown> } | undefined;
  const works = confirmationContent?.published_works;
  const hasWechatEntry = Boolean(works && Object.prototype.hasOwnProperty.call(works, 'wechat'));
  const rawWechat = works?.wechat;
  const wechat = rawWechat && typeof rawWechat === 'object' && !Array.isArray(rawWechat)
    ? rawWechat as {work_url?: unknown; published_url?: unknown; work_id?: unknown} : null;
  const canEnterWechat = !hasWechatEntry || Boolean(wechat && !wechat.work_url && !wechat.published_url);
  const unverifiedWorkId = Boolean(wechat?.work_id);
  const canSupplement = Boolean(taskId && taskRevision && task?.target_platforms?.includes('wechat')
    && approved && approved.status === 'published_locked' && approvedContent?.status === 'approved' && approvedContent.platform_versions?.wechat
    && confirmation && confirmationContent?.confirmed === true && canEnterWechat && !supplement);
  const latestContext = useRef({ taskId, taskRevision, approvedId: approved?.artifact_id, approvedHash: approved?.content_hash, confirmationId: confirmation?.artifact_id, confirmationHash: confirmation?.content_hash });
  const previousTaskId = useRef(taskId);
  const taskEpoch = useRef(0);
  if (previousTaskId.current !== taskId) {
    previousTaskId.current = taskId;
    taskEpoch.current += 1;
  }
  latestContext.current = { taskId, taskRevision, approvedId: approved?.artifact_id, approvedHash: approved?.content_hash, confirmationId: confirmation?.artifact_id, confirmationHash: confirmation?.content_hash };
  useEffect(() => {
    setSupplementUrl(''); setSupplementEvidence(''); setSupplementPublishedAt('');
  }, [taskId]);
  useEffect(() => () => {
    latestContext.current = { taskId: null, taskRevision: null, approvedId: undefined, approvedHash: undefined, confirmationId: undefined, confirmationHash: undefined };
  }, []);

  const bindingMatchesProject = Boolean(
    binding && selectedProjectId && binding.project_id === selectedProjectId,
  );
  const enqueueTarget = buildGeoSyncActionTarget(taskId, taskRevision);
  const recoveringDeadSameRevision = Boolean(
    latestEvent?.status === 'dead'
    && enqueueTarget
    && latestEvent.message_id === enqueueTarget.message_id
    && latestEvent.source_revision === enqueueTarget.source_revision,
  );
  const nextAction = nextGeoSyncAction({
    hasTask: Boolean(taskId),
    selectedProjectId,
    syncLoaded,
    bindingProjectId: binding?.project_id,
    latestStatus: latestEvent?.status,
    nextAttemptAt: latestEvent?.next_attempt_at,
  });
  const dispatchableEvent = selectLatestDispatchableGeoSyncEvent(
    orderedEvents,
    {
      hasTask: Boolean(taskId),
      selectedProjectId,
      syncLoaded,
      bindingProjectId: binding?.project_id,
    },
  );
  const earliestBlockingEvent = findEarliestBlockingGeoSyncEvent(
    orderedEvents,
    dispatchableEvent?.source_revision ?? latestEvent?.source_revision,
  );

  const refreshState = async () => {
    await Promise.all([taskQuery.mutate(), syncQuery.mutate()]);
  };

  const run = async (
    key: string,
    operation: () => Promise<string>,
  ) => {
    setBusy(key);
    setNotice(null);
    try {
      const text = await operation();
      setNotice({ kind: 'info', text });
    } catch (error) {
      setNotice({ kind: 'error', text: `操作失败：${errorMessage(error)}` });
    } finally {
      setBusy('');
    }
  };

  // 投递/入队/重排的 HTTP 响应本身就是权威事件，先写进缓存再后台回读；
  // 远端审计要经出站通道排队（实测最长 60 秒），等它会让人以为「投递没生效」。
  const applyAuthoritativeEvent = (event: GeoSyncEvent) => {
    void syncQuery.mutate(
      (current) => (current
        ? {
          ...current,
          events: [
            ...current.events.filter((item) => item.message_id !== event.message_id),
            event,
          ],
        }
        : current),
      { revalidate: false },
    );
    void syncQuery.mutate();
  };

  const bindBothSides = async () => {
    if (!taskId || !selectedProjectId) return;
    const targetEpoch = taskEpoch.current;
    const targetTaskId = taskId;
    await run('bind', async () => {
      const result = await bindGeoTask(targetTaskId, selectedProjectId);
      if (taskEpoch.current !== targetEpoch || latestContext.current.taskId !== targetTaskId) {
        return '任务已切换，忽略过期绑定响应；请查看当前任务状态。';
      }
      // 不 await：回执要立刻落到界面上，后台状态刷新（含 4~5 秒的远端审计）另起。
      void syncQuery.mutate();
      return `双端绑定已被 GEO 接受（HTTP ${result.geo_status_code}），任务绑定项目 #${result.binding.project_id}`;
    });
  };

  const saveExternalVideoWork = async () => {
    if (!taskId || !extUrl.trim()) return;
    await run('external-video', async () => {
      await fetcher(`/api/tasks/${encodeURIComponent(taskId)}/external-published-works`, {
        method: 'POST',
        body: JSON.stringify({
          works: [
            {
              platform: extPlatform,
              work_url: extUrl.trim(),
              title: extTitle.trim() || task?.title || '',
            },
          ],
          sync_geo_if_completed: true,
        }),
      });
      setExtUrl('');
      setExtTitle('');
      await refreshState();
      return `已合流外部视频链接（${extPlatform}），可同步进入 GEO 统一战报。`;
    });
  };

  const savePublishedWork = async () => {
    if (!canSupplement || !taskId || !taskRevision || !approved || !confirmation) return;
    const confirmedEpoch = taskEpoch.current;
    if (!(await confirm({
      title: '登记人工核实的公众号作品',
      message: `请确认已实际发表，且链接对应本任务批准稿。任务：${taskId}；作品：${supplementUrl.trim()}。保存后会生成新修订；需重新入队并投递才能同步 GEO。`,
      confirmLabel: '确认登记',
    }))) return;
    const latest = latestContext.current;
    if (taskEpoch.current !== confirmedEpoch || latest.taskId !== taskId || latest.taskRevision !== taskRevision || latest.approvedId !== approved.artifact_id || latest.approvedHash !== approved.content_hash || latest.confirmationId !== confirmation.artifact_id || latest.confirmationHash !== confirmation.content_hash) {
      setNotice({ kind: 'error', text: '任务或其修订已变化，请重新核对后登记。' });
      return;
    }
    await run('supplement', async () => {
      await fetcher(`/api/tasks/${encodeURIComponent(taskId)}/published-work-supplement`, {
        method: 'POST',
        body: JSON.stringify({ platform: 'wechat', work_url: supplementUrl.trim(), evidence: supplementEvidence.trim(),
          published_at: supplementPublishedAt.trim(), expected_revision: taskRevision,
          expected_approved_artifact_id: approved.artifact_id, expected_approved_content_hash: approved.content_hash,
          expected_confirmation_artifact_id: confirmation.artifact_id, expected_confirmation_content_hash: confirmation.content_hash }),
      });
      await taskQuery.mutate();
      setSupplementUrl(''); setSupplementEvidence(''); setSupplementPublishedAt('');
      return '已登记人工核实的公众号作品，请重新入队当前修订并投递。';
    });
  };

  const enqueueCurrentRevision = async () => {
    if (!taskId || !bindingMatchesProject || !enqueueTarget) return;
    const targetEpoch = taskEpoch.current;
    const targetTaskId = taskId;
    if (!(await confirm({
      title: '入队当前修订',
      message: geoSyncEnqueueConfirmation(enqueueTarget, recoveringDeadSameRevision),
      confirmLabel: '确认入队',
    }))) return;
    if (taskEpoch.current !== targetEpoch || latestContext.current.taskId !== targetTaskId) {
      setNotice({ kind: 'error', text: '任务已切换，已取消过期入队操作。' });
      return;
    }
    await run('enqueue', async () => {
      const event = await enqueueGeoTaskSync(targetTaskId);
      if (taskEpoch.current !== targetEpoch || latestContext.current.taskId !== targetTaskId) {
        return '任务已切换，已忽略过期入队回执。';
      }
      applyAuthoritativeEvent(event);
      return `事件 ${event.message_id} 已返回；权威状态：${geoSyncStatusLabel(event.status)}`;
    });
  };

  const dispatchOne = async () => {
    if (!dispatchableEvent) return;
    const targetEpoch = taskEpoch.current;
    const targetTaskId = taskId;
    if (!(await confirm({
      title: '受控投递 1 条',
      message: geoSyncDispatchConfirmation(dispatchableEvent),
      confirmLabel: '确认投递',
    }))) return;
    if (taskEpoch.current !== targetEpoch || latestContext.current.taskId !== targetTaskId) {
      setNotice({ kind: 'error', text: '任务已切换，已取消过期投递操作。' });
      return;
    }
    await run(`dispatch-${dispatchableEvent.message_id}`, async () => {
      const result = await dispatchGeoSyncEvent(dispatchableEvent.message_id);
      if (taskEpoch.current !== targetEpoch || latestContext.current.taskId !== targetTaskId) {
        return '任务已切换，已忽略过期投递回执。';
      }
      applyAuthoritativeEvent(result);
      return `事件 ${result.message_id} 已定向处理；权威状态：${geoSyncStatusLabel(result.status)}`;
    });
  };

  const requeueInDoubt = async (event: GeoSyncEvent) => {
    if (!canRequeueGeoSync(event.status)) return;
    const targetEpoch = taskEpoch.current;
    const targetTaskId = taskId;
    if (!(await confirm({
      title: '人工确认后重排',
      message: `事件 ${event.message_id} 的上次导入结果未知。人工重排可能造成重复写入，确认已核对 GEO 后仍要重排吗？`,
      confirmLabel: '确认重排',
      tone: 'danger',
    }))) return;
    if (taskEpoch.current !== targetEpoch || latestContext.current.taskId !== targetTaskId) {
      setNotice({ kind: 'error', text: '任务已切换，已取消过期重排操作。' });
      return;
    }
    await run(`requeue-${event.message_id}`, async () => {
      const updated = await requeueGeoSyncEvent(event.message_id);
      if (taskEpoch.current !== targetEpoch || latestContext.current.taskId !== targetTaskId) {
        return '任务已切换，已忽略过期重排回执。';
      }
      applyAuthoritativeEvent(updated);
      return `人工重排请求已返回；权威状态：${geoSyncStatusLabel(updated.status)}`;
    });
  };

  const guidance: Record<typeof nextAction, string> = {
    select_task: '请先在工作台选择一个当前任务。',
    select_project: '请先选择要接收数据的 GEO 项目。',
    loading: '正在读取 GEO 回流状态：读回来之前不给绑定结论，也不开放绑定动作。',
    bind: '第一步：在创作工作台和 GEO 两端建立同一任务绑定。',
    binding_mismatch: `当前任务已绑定 GEO 项目 #${binding?.project_id ?? '—'}，请切回该项目；系统不会静默改绑。`,
    enqueue: '第二步：把当前任务修订生成一个持久化 outbox 事件。',
    dispatch: '第三步：按事件 ID 定向处理当前任务中的可投递事件。',
    wait: latestEvent?.status === 'retry_wait'
      ? `等待重试时间 ${formatTime(latestEvent.next_attempt_at)}，到期后再受控投递。`
      : '事件正在发送，请等待后台返回确定状态。',
    requeue: '结果未知：必须先核对 GEO，再由人工显式重排。',
    failed: latestEvent?.status === 'dead'
      && enqueueTarget
      && latestEvent.source_revision !== enqueueTarget.source_revision
      ? `最新事件已终止投递；当前任务已是 revision ${enqueueTarget.source_revision}，请核对后按上方新目标入队。`
      : geoSyncDeadGuidance(enqueueTarget),
    complete: '当前最新事件已送达；后续任务修订仍可再次入队。',
  };

  const loadError = taskQuery.error || syncQuery.error;

  return (
    <section className="rounded-xl border border-brand-ink/8 bg-brand-surface p-5 shadow-sm space-y-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <div className="flex items-center gap-2">
            <UploadCloud size={17} className="text-brand-teal" />
            <h2 className="text-[14px] font-bold">当前任务 → GEO 数据回流</h2>
          </div>
          <p className="mt-1 text-[11px] text-brand-faint">先双端绑定，再入队当前修订，最后由你触发受控投递。只有 status=in_doubt 可人工重排；dead 同 revision 恢复还需 payload 已修复且变化，并由你明确授权。</p>
        </div>
        <button
          type="button"
          className={secondaryButtonClass}
          disabled={busy !== ''}
          onClick={() => void refreshState()}
        >
          <RefreshCw size={12} className={taskQuery.isLoading || syncQuery.isLoading ? 'animate-spin' : ''} />
          刷新状态
        </button>
      </div>

      <div className="grid gap-2 md:grid-cols-2">
        <div className="rounded-lg bg-brand-canvas p-3">
          <p className="text-[10px] text-brand-faint">当前任务</p>
          <p className="mt-1 truncate text-[13px] font-semibold">{task?.title ?? '未选择当前任务'}</p>
          <p className="mt-1 break-all text-[10px] text-brand-faint">{taskId ?? '—'}</p>
        </div>
        <div className="rounded-lg bg-brand-canvas p-3">
          <p className="text-[10px] text-brand-faint">当前 GEO 项目</p>
          <p className="mt-1 truncate text-[13px] font-semibold">{selectedProject?.name ?? '未选择项目'}</p>
          <p className="mt-1 text-[10px] text-brand-faint">{selectedProjectId ? `项目 #${selectedProjectId}` : '—'}</p>
        </div>
      </div>

      {loadError && (
        <div className="flex items-start gap-2 rounded-lg border border-rose-200 bg-rose-50 p-3 text-[12px] text-rose-700">
          <AlertTriangle size={15} className="mt-0.5 shrink-0" />
          <span>数据回流状态加载失败：{errorMessage(loadError)}</span>
        </div>
      )}

      {canSupplement && (
        <div className="space-y-2 rounded-lg border border-brand-ink/6 p-3">
          <p className="text-[12px] font-semibold">补充已发表的公众号作品</p>
          <p className="text-[11px] text-brand-faint">请核对文章标题、公开链接与本任务批准稿；登记会保留原发布确认，不会发布文章。</p>
          {unverifiedWorkId && <p className="text-[11px] text-amber-700">已有作品 ID，但缺少可验证的公开链接，暂不能确认对应关系。</p>}
          <label className="block text-[11px]">公开文章链接
            <input className="mt-1 w-full rounded border border-brand-ink/10 px-2 py-1" value={supplementUrl} onChange={(e) => setSupplementUrl(e.target.value)} placeholder="https://mp.weixin.qq.com/s/…" />
          </label>
          <label className="block text-[11px]">人工核实依据
            <input className="mt-1 w-full rounded border border-brand-ink/10 px-2 py-1" value={supplementEvidence} onChange={(e) => setSupplementEvidence(e.target.value)} placeholder="例如：公众号后台发表列表中核对标题和链接" />
          </label>
          <label className="block text-[11px]">发表时间（可选，须带时区）
            <input className="mt-1 w-full rounded border border-brand-ink/10 px-2 py-1" value={supplementPublishedAt} onChange={(e) => setSupplementPublishedAt(e.target.value)} placeholder="2026-11-10T20:24:40+08:00" />
          </label>
          <button type="button" className={secondaryButtonClass} disabled={busy !== '' || unverifiedWorkId || !supplementUrl.trim() || supplementEvidence.trim().length < 6} onClick={() => void savePublishedWork()}>登记人工核实作品</button>
        </div>
      )}

      {taskId && (
        <div className="space-y-2.5 rounded-lg border border-brand-ink/6 p-3">
          <div>
            <p className="text-[12px] font-semibold">合流同选题已发视频链接（抖音 / 快手 / 视频号 / B 站）</p>
            <p className="text-[11px] text-brand-faint">把通过 video-publisher 发出的视频 HTTPS 链接并入本任务，与 5 篇图文在 GEO 8013 中统一归因评测。</p>
          </div>
          {Object.keys(externalWorksMap).length > 0 && (
            <div className="space-y-1 rounded-md bg-brand-canvas p-2 text-[11px]">
              {Object.entries(externalWorksMap).map(([plat, item]) => (
                <div key={plat} className="flex items-center justify-between gap-2">
                  <span className="font-semibold text-brand-primary">{plat}</span>
                  <span className="truncate font-mono text-[10px] text-brand-secondary">{item?.work_url ?? ''}</span>
                </div>
              ))}
            </div>
          )}
          <div className="grid gap-2 sm:grid-cols-[130px_1fr]">
            <select
              className="rounded border border-brand-ink/10 bg-brand-canvas px-2 py-1.5 text-[12px]"
              value={extPlatform}
              onChange={(e) => setExtPlatform(e.target.value as 'douyin' | 'kuaishou' | 'shipinhao' | 'bilibili')}
            >
              <option value="douyin">抖音视频</option>
              <option value="kuaishou">快手视频</option>
              <option value="shipinhao">微信视频号</option>
              <option value="bilibili">B 站视频</option>
            </select>
            <input
              className="w-full rounded border border-brand-ink/10 bg-brand-canvas px-2.5 py-1.5 text-[12px]"
              value={extUrl}
              onChange={(e) => setExtUrl(e.target.value)}
              placeholder="粘贴 https:// 公开视频作品链接"
            />
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <input
              className="min-w-[200px] flex-1 rounded border border-brand-ink/10 bg-brand-canvas px-2.5 py-1.5 text-[12px]"
              value={extTitle}
              onChange={(e) => setExtTitle(e.target.value)}
              placeholder="可选：视频标题（留空默认取当前任务标题）"
            />
            <button
              type="button"
              className={secondaryButtonClass}
              disabled={busy !== '' || !extUrl.trim()}
              onClick={() => void saveExternalVideoWork()}
            >
              登记视频外链
            </button>
          </div>
        </div>
      )}

      {binding && !bindingMatchesProject && selectedProjectId && (
        <div className="flex items-start gap-2 rounded-lg border border-amber-200 bg-amber-50 p-3 text-[12px] text-amber-800">
          <AlertTriangle size={15} className="mt-0.5 shrink-0" />
          <span>绑定不一致：任务权威绑定为项目 #{binding.project_id}，当前选择项目 #{selectedProjectId}。请切换项目后继续。</span>
        </div>
      )}

      <div className="rounded-lg border border-brand-ink/6 p-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="text-[12px] font-semibold text-brand-secondary">GEO 远端审计</p>
          <span className="rounded-full bg-brand-canvas px-2 py-0.5 text-[10px] font-semibold text-brand-secondary">
            {remote ? remoteStatusLabel(remote.status) : '尚未加载'}
          </span>
        </div>
        <div className="mt-3 grid gap-3 md:grid-cols-2">
          <div className="rounded-lg bg-brand-canvas p-3">
            <p className="text-[10px] text-brand-faint">远端绑定（当前任务）</p>
            {remoteBinding ? (
              <>
                <p className="mt-1 text-[12px] font-semibold">
                  {remoteBinding.status} / 项目 #{remoteBinding.project_id}
                </p>
                <p className="mt-1 break-all font-mono text-[10px] text-brand-faint">
                  {remoteBinding.source_task_id}
                </p>
              </>
            ) : (
              <p className="mt-1 text-[11px] text-brand-faint">未找到当前任务对应的远端绑定。</p>
            )}
          </div>
          <div className="rounded-lg bg-brand-canvas p-3">
            <p className="text-[10px] text-brand-faint">最近入站消息（当前任务共 {remoteInbox.length} 条）</p>
            {latestRemoteInbox ? (
              <>
                <p className="mt-1 text-[12px] font-semibold">
                  revision {latestRemoteInbox.source_revision} / {latestRemoteInbox.status}
                </p>
                <p className="mt-1 break-all font-mono text-[10px] text-brand-faint">
                  {latestRemoteInbox.message_id}
                </p>
              </>
            ) : (
              <p className="mt-1 text-[11px] text-brand-faint">当前任务尚无 GEO inbox 记录。</p>
            )}
          </div>
        </div>
        {remote?.error_code && (
          <p className="mt-2 break-all font-mono text-[10px] text-rose-700">
            审计错误：{remote.error_code}
          </p>
        )}
      </div>

      <div className="rounded-lg border border-brand-ink/6 px-3 py-2 text-[12px] text-brand-secondary">
        <p>{guidance[nextAction]}</p>
        <p className="mt-1 text-[10px] text-brand-faint">
          绑定状态：{geoSyncBindingSummary(syncLoaded, binding)}
          {' · '}事件数：{geoSyncEventCountLabel(syncLoaded, events?.length)}
        </p>
        {earliestBlockingEvent && (
          <p className="mt-1 text-[11px] text-amber-700">
            串行阻断：更低版本 revision {earliestBlockingEvent.source_revision}（{geoSyncStatusLabel(earliestBlockingEvent.status)}，{earliestBlockingEvent.message_id}）尚未终结，须先处置该版本才可投递更高版本。
          </p>
        )}
      </div>

      <div className="grid gap-2 md:grid-cols-2">
        <div className="rounded-lg border border-brand-ink/6 bg-brand-canvas p-3">
          <p className="text-[10px] font-semibold text-brand-secondary">入队目标</p>
          {enqueueTarget ? (
            <>
              <p className="mt-1 text-[10px] text-brand-faint">revision {enqueueTarget.source_revision}</p>
              <p className="mt-1 break-all font-mono text-[10px] text-brand-secondary">{enqueueTarget.message_id}</p>
            </>
          ) : (
            <p className="mt-1 text-[10px] text-brand-faint">等待当前任务 revision。</p>
          )}
        </div>
        <div className="rounded-lg border border-brand-ink/6 bg-brand-canvas p-3">
          <p className="text-[10px] font-semibold text-brand-secondary">投递目标</p>
          {dispatchableEvent ? (
            <>
              <p className="mt-1 text-[10px] text-brand-faint">revision {dispatchableEvent.source_revision}</p>
              <p className="mt-1 break-all font-mono text-[10px] text-brand-secondary">{dispatchableEvent.message_id}</p>
            </>
          ) : (
            <p className="mt-1 text-[10px] text-brand-faint">当前最新事件不可投递；不会回退选择旧事件。</p>
          )}
        </div>
      </div>

      <div className="flex flex-wrap gap-2">
        <button
          type="button"
          className={actionButtonClass}
          disabled={!taskId || !selectedProjectId || !syncLoaded || Boolean(binding) || busy !== '' || Boolean(loadError)}
          onClick={() => void bindBothSides()}
        >
          <Link2 size={13} />双端绑定
        </button>
        <button
          type="button"
          className={secondaryButtonClass}
          disabled={!bindingMatchesProject || !enqueueTarget || busy !== '' || Boolean(loadError)}
          onClick={() => void enqueueCurrentRevision()}
        >
          <UploadCloud size={13} />入队当前修订
        </button>
        <button
          type="button"
          className={secondaryButtonClass}
          disabled={!dispatchableEvent || busy !== '' || Boolean(loadError)}
          onClick={() => void dispatchOne()}
        >
          <Send size={13} />受控投递 1 条
        </button>
      </div>

      {notice && (
        <div className={`rounded-lg border px-3 py-2 text-[12px] ${notice.kind === 'error' ? 'border-rose-200 bg-rose-50 text-rose-700' : 'border-brand-ink/8 bg-brand-canvas text-brand-secondary'}`}>
          {notice.text}
        </div>
      )}

      {!events?.length ? (
        <p className="text-[12px] text-brand-faint">
          {syncLoaded
            ? '当前任务没有 outbox 事件，尚无可展示的投递结果。'
            : '正在读取 outbox 事件，请等待本次状态返回。'}
        </p>
      ) : (
        <div className="space-y-2">
          {orderedEvents.map((event) => (
            <article key={event.message_id} className="rounded-lg border border-brand-ink/6 p-3">
              <div className="flex flex-wrap items-start justify-between gap-2">
                <div>
                  <div className="flex flex-wrap items-center gap-2">
                    <span className={`rounded-full px-2 py-0.5 text-[10px] font-semibold ${statusClass(event.status)}`}>
                      {geoSyncStatusLabel(event.status)}
                    </span>
                    <span className="text-[10px] text-brand-faint">revision {event.source_revision}</span>
                    <span className="text-[10px] text-brand-faint">尝试 {event.attempt_count} 次</span>
                  </div>
                  <p className="mt-1 break-all font-mono text-[10px] text-brand-secondary">{event.message_id}</p>
                </div>
                {canRequeueGeoSync(event.status) && (
                  <button
                    type="button"
                    className="inline-flex items-center gap-1 rounded-lg border border-rose-200 px-2.5 py-1.5 text-[11px] font-semibold text-rose-700 disabled:opacity-40"
                    disabled={busy !== ''}
                    onClick={() => void requeueInDoubt(event)}
                  >
                    <RotateCcw size={11} />人工确认后重排
                  </button>
                )}
              </div>
              <dl className="mt-3 grid gap-2 text-[10px] text-brand-secondary sm:grid-cols-2 lg:grid-cols-4">
                <div><dt className="text-brand-faint">execution mode</dt><dd>{String(event.payload.source_execution_mode ?? '未声明')}</dd></div>
                <div><dt className="text-brand-faint">创建时间</dt><dd>{formatTime(event.created_at)}</dd></div>
                <div><dt className="text-brand-faint">下次尝试</dt><dd>{formatTime(event.next_attempt_at)}</dd></div>
                <div><dt className="text-brand-faint">送达时间</dt><dd>{formatTime(event.delivered_at)}</dd></div>
              </dl>
              {(event.last_error_code || event.last_error) && (
                <div className="mt-3 rounded-lg border border-rose-100 bg-rose-50 p-2 text-[11px] text-rose-700">
                  <p className="font-mono">{event.last_error_code ?? 'UNKNOWN_ERROR'}</p>
                  <p className="mt-1 whitespace-pre-wrap">{event.last_error ?? '后台未提供错误详情'}</p>
                </div>
              )}
              {event.status === 'delivered' && (
                <div className="mt-3 rounded-lg border border-emerald-100 bg-emerald-50/60 p-3">
                  <p className="text-[11px] font-semibold text-emerald-800">GEO 导入回执</p>
                  {event.receipt ? (
                    <>
                      <dl className="mt-2 grid gap-2 text-[10px] text-brand-secondary sm:grid-cols-2 lg:grid-cols-4">
                        <div><dt className="text-brand-faint">创建数量</dt><dd>{formatReceiptCount(event.receipt.created_count)}</dd></div>
                        <div><dt className="text-brand-faint">更新数量</dt><dd>{formatReceiptCount(event.receipt.updated_count)}</dd></div>
                        <div><dt className="text-brand-faint">归档数量</dt><dd>{formatReceiptCount(event.receipt.archived_count)}</dd></div>
                        <div><dt className="text-brand-faint">幂等跳过数量</dt><dd>{formatReceiptCount(event.receipt.skipped_existing_count)}</dd></div>
                      </dl>
                      <dl className="mt-3 grid gap-2 text-[10px] text-brand-secondary sm:grid-cols-2">
                        <div><dt className="text-brand-faint">创建记录 IDs</dt><dd className="break-all">{formatRecordIds(event.receipt.created_record_ids)}</dd></div>
                        <div><dt className="text-brand-faint">更新记录 IDs</dt><dd className="break-all">{formatRecordIds(event.receipt.updated_record_ids)}</dd></div>
                        <div><dt className="text-brand-faint">归档记录 IDs</dt><dd className="break-all">{formatRecordIds(event.receipt.archived_record_ids)}</dd></div>
                        <div><dt className="text-brand-faint">跳过记录 IDs</dt><dd className="break-all">{formatRecordIds(event.receipt.skipped_record_ids)}</dd></div>
                        <div><dt className="text-brand-faint">索引检测 IDs</dt><dd className="break-all">{formatRecordIds(event.receipt.indexing_check_ids)}</dd></div>
                        <div><dt className="text-brand-faint">回执消息 ID</dt><dd className="break-all font-mono">{event.receipt.message_id || '未返回'}</dd></div>
                      </dl>
                    </>
                  ) : (
                    <p className="mt-1 text-[10px] text-amber-800">该送达事件尚未返回可核验的最小化回执。</p>
                  )}
                </div>
              )}
            </article>
          ))}
        </div>
      )}
    </section>
  );
}
