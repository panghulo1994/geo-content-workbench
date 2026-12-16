import { useState } from 'react';
import { appUrl } from '../../api/appUrl';
import { toast } from 'sonner';
import { useSWRConfig } from 'swr';
import {
  ShieldAlert,
  FileCheck,
  AlertTriangle,
  RotateCcw,
  CheckCheck,
  Clock3,
  MessageSquarePlus,
  MonitorSmartphone,
} from 'lucide-react';
import { fetcher, useAssistantStatus, useTasks } from '../../api/fetcher';
import { autoAdvanceTask, describeAdvancePause } from '../../utils/advance';
import { labelGate, reworkReasons } from '../../utils/labels';
import { IS_COMMUNITY_BUILD } from '../../buildVariant';
import {
  buildManualSelfReviewResults,
  buildManualPublishedWorks,
  type ManualSelfReviewStatus,
  type ManualPublishedWorkInput,
} from '../../utils/manualPublishConfirmation';
import { getPlatformMeta } from '../../utils/platforms';
import { firstCommentDefaultSkipPlatformCodes } from '../../utils/formatters';
import { selectCurrentOpenGates, selectCurrentStageRunEvidence } from '../../utils/runState';
import type { Artifact, TaskView } from '../../api/types';
import Button from '../ui/Button';
import { Card } from '../ui/Card';
import FactReviewSummary from './FactReviewSummary';

function extractErrorDetail(err: unknown, fallback: string): string {
  if (err instanceof Error) {
    if ('details' in err && err.details !== undefined && err.details !== null) {
      const detailsStr = typeof err.details === 'string' ? err.details : JSON.stringify(err.details);
      return `${err.message} (${detailsStr})`;
    }
    return err.message;
  }
  if (typeof err === 'string' && err) return err;
  if (err && typeof err === 'object') {
    const message = 'message' in err && typeof err.message === 'string' ? err.message : '';
    const details = 'details' in err && err.details !== undefined && err.details !== null ? err.details : undefined;
    if (details !== undefined) {
      const detailsStr = typeof details === 'string' ? details : JSON.stringify(details);
      return message ? `${message} (${detailsStr})` : detailsStr;
    }
    if (message) return message;
  }
  return fallback;
}
export default function GatePanel({ taskView, artifacts }: { taskView: TaskView; artifacts: Artifact[] }) {
  const [evidenceText, setEvidenceText] = useState('');
  const [publishedWorksInput, setPublishedWorksInput] = useState<Record<string, ManualPublishedWorkInput>>({});
  const [selfReviewStatuses, setSelfReviewStatuses] = useState<Record<string, ManualSelfReviewStatus>>({});
  const [isSubmitting, setIsSubmitting] = useState(false);
  const { mutate } = useTasks();
  const { mutate: globalMutate } = useSWRConfig();
  const { data: assistantStatus, error: assistantError } = useAssistantStatus(taskView.task?.execution_group);

  const currentStageGates = selectCurrentOpenGates(taskView);
  const gate = currentStageGates[currentStageGates.length - 1];
  const taskId = taskView.task?.task_id;

  if (!gate) {
    if (taskView.stage?.id !== 'topic_research' ||
        (taskView.task?.status !== 'blocked' && taskView.task?.status !== 'needs_revision')) return null;
    const attempt = selectCurrentStageRunEvidence(taskView);
    if (attempt?.status !== 'failed' && attempt?.status !== 'blocked') return null;
    const startedAt = Date.parse(attempt.started_at ?? '');
    const latestError = taskView.errors
      ?.filter((error) => error.stage_id === attempt.stage_id && Date.parse(error.created_at ?? '') >= startedAt)
      .slice(-1)[0];
    if (latestError) {
      return (
        <Card className="border-brand-red/20">
          <div className="flex items-center gap-3 border-b border-brand-ink/6 px-5 py-4 text-brand-red">
            <AlertTriangle size={18} />
            <h3 className="text-[15px] font-semibold">选题研究没有形成有效候选</h3>
          </div>
          <div className="px-5 py-5">
            <p className="max-w-[720px] text-[13px] leading-relaxed text-brand-secondary">
              {latestError.message || '当前没有可确认的选题建议。'}
            </p>
            <div className="mt-4 rounded-xl bg-brand-canvas px-4 py-3 text-[12px] leading-relaxed text-brand-secondary">
              <strong className="text-brand-primary">怎么处理：</strong>
              补充更具体的选题方向，或上传非空的 .md 企业资料或参考文档，然后在上方运行状态条点击「继续推进」。
            </div>
          </div>
        </Card>
      );
    }
    return null;
  }

  const isPublish = gate.stage_id === 'manual_publish_gate';
  const isFirstCommentPublish = !IS_COMMUNITY_BUILD && gate.stage_id === 'first_comment_publish_gate';
  const isFactGate = gate.stage_id === 'fact_gate';
  const isTopicGate = gate.stage_id === 'topic_gate';
  const isPrefillGate = gate.stage_id === 'prefill_gate';
  const isFirstComment = !IS_COMMUNITY_BUILD && gate.stage_id === 'first_comment_gate';
  const isSelfReview = gate.stage_id === 'self_review_gate';
  const isPostPublishReview = isFirstComment || isSelfReview;

  const { title: gateTitle, hint: gateHint } = IS_COMMUNITY_BUILD && isPrefillGate
    ? { title: '人工确认交付文案', hint: '请核对各平台文案；发布和素材准备由你在工作台之外完成。' }
    : labelGate(gate.stage_id, gate.gate_id);

  const topicReady = !isTopicGate || artifacts.some((a) => a.artifact_type === 'topic_brief');
  const isDocumentQuickPass = isFactGate && gate.review?.quick_pass?.available === true;

  const approveLabel = isPublish
    ? '确认已在平台发布'
    : isSelfReview
      ? '保存自评记录并进入复盘'
    : isFirstCommentPublish
      ? '确认首评已手动发布'
      : isFirstComment
        ? '确认自评内容'
        : isPrefillGate
          ? '确认交付包，进入发布准备'
        : isTopicGate && !topicReady
          ? '等待选题候选生成'
          : isDocumentQuickPass
            ? '按上传文档核验通过'
            : '确认通过';

  const decisionType = (isPublish || isFirstCommentPublish) ? 'confirm_manual_action' : 'approve';
  const confirmationMode = isDocumentQuickPass ? 'document_quick_pass' : 'manual';
  const handoffArtifact = artifacts.find((artifact) => artifact.artifact_type === 'manual_handoff_package');
  const handoff = handoffArtifact?.content as
    | { target_platforms?: string[]; platform_versions?: Record<string, { title?: string; body?: string }> }
    | undefined;
  const manualHandoffPlatforms =
    Array.isArray(handoff?.target_platforms) ? handoff.target_platforms : [];
  const selfReviewReady = manualHandoffPlatforms.length > 0 && manualHandoffPlatforms.every(
    (platform) => selfReviewStatuses[platform] === 'posted_manually' || selfReviewStatuses[platform] === 'not_posted',
  );

  const evidencePlaceholder = isPublish
    ? '例如：已核查各平台草稿，无排版错乱，手动发布已完成。'
    : isSelfReview
      ? '例如：已复核各平台实际发布内容，记录需要改进的表达或需要跟进的问题。'
    : isFirstComment
      ? '例如：已核对头条首评文案，确认只填不发。'
      : isPrefillGate
        ? (IS_COMMUNITY_BUILD ? '例如：已核对各平台文案的事实、用词与格式。' : '例如：各尺寸封面已核对，可以放行。')
        : '例如：已核对公告原文的数字和关键条款出处。';

  const coverAssets = artifacts.find((a) => a.artifact_type === 'media_package')?.content as
    | { assets?: Array<{ kind?: string; platform?: string; width?: number; height?: number; url?: string; preview_url?: string }> }
    | undefined;
  const covers = Array.isArray(coverAssets?.assets)
    ? coverAssets!.assets!.filter((item) => item.kind === 'cover')
    : [];

  const delivery = artifacts.find((a) => a.artifact_type === 'approved_delivery_package')?.content as
    | {
        target_platforms?: string[];
        platform_versions?: Record<
          string,
          { title?: string; first_comment?: string }
        >;
      }
    | undefined;
  const commentPlatforms = IS_COMMUNITY_BUILD
    ? manualHandoffPlatforms
    : Array.isArray(delivery?.target_platforms)
      ? delivery!.target_platforms!
      : Object.keys(delivery?.platform_versions || {});
  const defaultSkip = new Set<string>(firstCommentDefaultSkipPlatformCodes);
  const browserOnline =
    assistantStatus?.service === 'online' &&
    !assistantError &&
    assistantStatus?.browser?.status === 'online';
  const approveDisabled = (!topicReady && isTopicGate) || (isSelfReview && !selfReviewReady);
  const submitDecision = async (
    decision: string,
    options?: {
      successMessage?: string;
      advance?: boolean;
    },
  ) => {
    if (isSubmitting || !taskId || !gate) return;
    setIsSubmitting(true);
    let decisionWritten = false;
    try {
      const payload: Record<string, unknown> = {
        decision,
        confirmation_mode: decision === 'rework' ? 'manual' : confirmationMode,
        evidence: [evidenceText.trim()].filter(Boolean),
      };
      if (isPublish && manualHandoffPlatforms.length > 0 && decision === 'confirm_manual_action') {
        payload.approved_content = {
          published_works: buildManualPublishedWorks(manualHandoffPlatforms, publishedWorksInput),
        };
      }
      if (isSelfReview && decision === 'approve') {
        payload.approved_content = buildManualSelfReviewResults(
          manualHandoffPlatforms,
          selfReviewStatuses,
        );
      }
      await fetcher(
        `/api/tasks/${encodeURIComponent(taskId)}/gates/${encodeURIComponent(gate.gate_instance_id)}/decisions`,
        { method: 'POST', body: JSON.stringify(payload) },
      );
      decisionWritten = true;
      setEvidenceText('');
      if (options?.advance !== false) {
        const result = await autoAdvanceTask(taskId, { mutate });
        if (result.outcome === 'error') {
          const detail = extractErrorDetail(result.error, result.reason || '自动推进失败');
          toast.error(`门禁确认已写入，但后续推进失败：${detail}`);
        } else if (result.outcome === 'needs_operator') {
          toast.warning(result.reason || '流程已暂停，请人工核对后再继续');
        } else if (result.outcome === 'pause') {
          toast.info(options?.successMessage || describeAdvancePause(result.stage));
        } else if (result.outcome === 'terminal' || result.outcome === 'gone') {
          toast.success(
            options?.successMessage ||
              (decision === 'rework' ? '已退回，智能体将重做该阶段' : '已确认通过'),
          );
        } else {
          toast.success(
            options?.successMessage ||
              (decision === 'rework' ? '已退回，智能体将重做该阶段' : '已确认通过，流程自动继续'),
          );
        }
      } else {
        await mutate();
        toast.success(
          options?.successMessage ||
            (decision === 'rework' ? '已退回，智能体将重做该阶段' : '已确认通过'),
        );
      }
    } catch (error: unknown) {
      const detail = extractErrorDetail(error, '未知错误');
      if (decisionWritten) {
        toast.error(`门禁确认已写入，但后续推进失败：${detail}`);
      } else {
        toast.error(`提交失败：${detail}`);
      }
    } finally {
      setIsSubmitting(false);
    }
  };

  const parkCurrentTask = async () => {
    if (!isPostPublishReview || isSubmitting) return;
    setIsSubmitting(true);
    try {
      await fetcher('/api/tasks/current/clear', { method: 'POST', body: JSON.stringify({ task_id: taskId }) });
      await mutate();
      await globalMutate('/api/tasks/history');
      toast.success('已放回历史任务，自评节点还在；需要时去左侧历史里恢复');
    } catch (error: unknown) {
      toast.error(`放回历史失败：${error instanceof Error ? error.message : '未知错误'}`);
    } finally {
      setIsSubmitting(false);
    }
  };

  return (
    <Card className="border-slate-200/90 bg-white shadow-2xs dark:border-slate-800 dark:bg-slate-900">
      {/* 头部 */}
      <div className="flex items-start justify-between gap-4 border-b border-slate-100 px-6 py-4 dark:border-slate-800">
        <div className="flex items-start gap-3">
          <div className="grid h-9 w-9 flex-none place-items-center rounded-lg bg-amber-50 text-amber-600 dark:bg-amber-950/40 dark:text-amber-400">
            <ShieldAlert size={18} />
          </div>
          <div>
            <div className="flex items-center gap-2">
              <span className="text-[11px] font-semibold text-amber-600 dark:text-amber-400">人工复核流程闸门</span>
              <span className="h-1 w-1 rounded-full bg-slate-300 dark:bg-slate-700" />
              <span className="text-[11px] text-slate-400">按需确认放行</span>
            </div>
            <h2 className="mt-0.5 text-base font-bold tracking-tight text-slate-900 dark:text-slate-100">{gateTitle}</h2>
            {gateHint && <p className="mt-0.5 text-xs text-slate-500 dark:text-slate-400">{gateHint}</p>}
          </div>
        </div>
      </div>
      <div className="px-6 py-5">
        {/* 封面复核：内嵌封面预览 */}
        {isPrefillGate && !IS_COMMUNITY_BUILD && (
          <div className="mb-6 rounded-xl bg-brand-canvas p-4">
            <div className="mb-3 flex items-center gap-2">
              <FileCheck size={15} className="text-brand-teal" />
              <h3 className="text-[13px] font-semibold text-brand-primary">封面核对表（逐平台）</h3>
            </div>
            {covers.length > 0 ? (
              <div className="grid grid-cols-2 gap-3">
                {covers.map((cover, index) => (
                  <div key={index} className="flex flex-col gap-1.5 rounded-xl border border-brand-ink/6 bg-brand-surface p-3">
                    <div className="flex items-center justify-between text-[11px] font-semibold text-brand-secondary">
                      <span>{cover.platform || '通用平台'}</span>
                      <span className="font-mono text-brand-tertiary">
                        {cover.width}×{cover.height}
                      </span>
                    </div>
                    {(cover.preview_url || cover.url) && (
                      <div className="relative flex aspect-video w-full items-center justify-center overflow-hidden rounded-lg bg-brand-canvas">
                        <img src={appUrl(cover.preview_url || cover.url || '')} alt={`${cover.platform || '平台'}封面`} className="h-full w-full object-contain" />
                      </div>
                    )}
                  </div>
                ))}
              </div>
            ) : (
              <p className="rounded-lg bg-brand-surface px-3 py-3 text-center text-[12px] text-brand-tertiary">
                当前尚未生成封面资源
              </p>
            )}
            <p className="mt-3 text-[11px] leading-relaxed text-brand-tertiary">
              确认后进入发布准备。社区基础运行由你本人复制内容并在平台完成发布；作品链接和发布时间会由你登记，系统不会登录或发布。
            </p>
          </div>
        )}

        {/* 事实门禁：内嵌核查摘要 */}
        {isFactGate && <FactReviewSummary gate={gate} />}

        {/* 自评/首评：操作按钮放最前，避免被长预览挤出视野 */}
        {isFirstComment && (
          <div className="mb-5 rounded-2xl border border-brand-teal/25 bg-brand-tealSubtle px-4 py-4">
            <p className="text-[13px] font-semibold text-brand-primary">请选择下一步</p>
            <p className="mt-1 text-[12px] leading-relaxed text-brand-secondary">
              {isSelfReview
                ? '逐平台复制自评内容并由你本人决定是否发布，系统只记录你的选择，不登录平台或发送评论。'
                : browserOnline
                  ? '可由已连接的平台适配器把自评填入评论框；最终发送仍由你本人完成。'
                  : '社区基础运行不登录平台或代填评论。请复制自评内容，在平台手动发布后回到本任务登记完成。'}
              {'「先放一边」会把本任务放回历史。'}
            </p>
            {isFirstComment && <div className="mt-3 flex items-center gap-2 rounded-xl bg-brand-canvas/80 px-3.5 py-2.5">
              <MonitorSmartphone size={14} className={browserOnline ? 'text-brand-teal' : 'text-brand-red'} />
              <span className="text-[12px] text-brand-secondary">
                {/* 企业专用浏览器 CDP 端口 9245（历史文案曾写母体的 9244，勿回退） */}
                9245 浏览器：
                <strong className={browserOnline ? 'text-brand-teal' : 'text-brand-red'}>
                  {browserOnline ? '已连接' : '未连接'}
                </strong>
              </span>
              {!browserOnline && (
                <span className="text-[11px] text-brand-tertiary">
                  （将先自动拉起浏览器，再打开各平台作品页）
                </span>
              )}
            </div>}
            <div className="mt-3.5 flex flex-col gap-2.5 sm:flex-row sm:items-center">
              <Button
                size="lg"
                className="w-full sm:flex-[2]"
                loading={isSubmitting}
                onClick={() =>
                  void submitDecision('approve', {
                    successMessage: isSelfReview ? '已保存逐平台自评记录，进入数据复盘' : '已确认自评内容，进入首评操作',
                  })
                }
              >
                {!isSubmitting && <MessageSquarePlus size={16} />}
                {isSelfReview ? '保存自评记录' : '确认自评内容'}
              </Button>
              <Button
                variant="secondary"
                size="lg"
                className="w-full sm:flex-1"
                loading={isSubmitting}
                onClick={() => void parkCurrentTask()}
              >
                {!isSubmitting && <Clock3 size={15} />}
                先放一边
              </Button>
            </div>
          </div>
        )}

        {/* 自评/首评确认：展示将要只填不发的文案 */}
        {isPostPublishReview && (
          <div className="mb-5 rounded-xl bg-brand-canvas p-4">
            <div className="mb-3 flex items-center gap-2">
              <FileCheck size={15} className="text-brand-teal" />
              <h3 className="text-[13px] font-semibold text-brand-primary">发布后自评内容</h3>
            </div>
            {commentPlatforms.length > 0 ? (
              <div className="grid gap-3">
                {commentPlatforms.map((code) => {
                  const meta = getPlatformMeta(code);
                  const version = delivery?.platform_versions?.[code];
                  const skipped = !isSelfReview && defaultSkip.has(code);
                  const text = version?.first_comment?.trim() || '';
                  const selfReviewStatus = selfReviewStatuses[code] ?? '';
                  return (
                    <div key={code} className="rounded-xl border border-brand-ink/8 bg-brand-surface p-3.5">
                      <div className="mb-2 flex items-center justify-between gap-2">
                        <div className="flex items-center gap-2">
                          <span
                            className="grid h-8 w-8 place-items-center rounded-lg text-[12px] font-extrabold text-white"
                            style={{ background: meta.tile }}
                          >
                            {meta.glyph}
                          </span>
                          <strong className="text-[13px] text-brand-primary">{meta.label}</strong>
                        </div>
                        <span className={`text-[11px] font-semibold ${skipped ? 'text-brand-tertiary' : 'text-brand-teal'}`}>
                          {isSelfReview
                            ? selfReviewStatus === 'posted_manually' ? '已手动发布' : selfReviewStatus === 'not_posted' ? '未发布' : '待登记'
                            : skipped ? '默认跳过' : text ? '待填写' : '缺首评文案'}
                        </span>
                      </div>
                      {skipped ? (
                        <p className="text-[12px] leading-relaxed text-brand-tertiary">
                          该平台默认不自动填首评（可在后续版本支持手动开启）。
                        </p>
                      ) : (
                        <p className="whitespace-pre-wrap text-[12px] leading-relaxed text-brand-secondary">
                          {text || '当前交付包里没有该平台首评，请退回平台改写后重试。'}
                        </p>
                      )}
                      {version?.title && (
                        <p className="mt-2 text-[11px] text-brand-faint">匹配作品关键词：{version.title}</p>
                      )}
                      {isSelfReview && (
                        <label className="mt-3 grid gap-1 text-[11px] font-medium text-brand-secondary">
                          <span>自评状态</span>
                          <select
                            value={selfReviewStatus}
                            onChange={(event) => setSelfReviewStatuses((current) => ({
                              ...current,
                              [code]: event.target.value as ManualSelfReviewStatus,
                            }))}
                            aria-label={`${meta.label}自评状态`}
                            className="min-h-10 w-full rounded-lg border border-brand-ink/10 bg-brand-surface px-3 text-[12px] text-brand-primary focus:border-brand-teal focus:outline-none focus:ring-2 focus:ring-brand-teal/15"
                          >
                            <option value="">请选择</option>
                            <option value="posted_manually">已由本人手动发布</option>
                            <option value="not_posted">未发布，跳过</option>
                          </select>
                        </label>
                      )}
                      {code === 'kuaishou' && !skipped && (
                        <p className="mt-1 flex items-start gap-1 text-[11px] text-brand-amber">
                          <AlertTriangle size={12} aria-hidden="true" className="mt-0.5 flex-none" />
                          <span>快手会按最终标题自动定位；如实际发布标题有改动，请在识别失败后到首评执行台补填作品链接。</span>
                        </p>
                      )}
                    </div>
                  );
                })}
              </div>
            ) : (
              <p className="rounded-lg bg-brand-surface px-3 py-3 text-center text-[12px] text-brand-tertiary">
                暂无平台首评可预览
              </p>
            )}
          </div>
        )}

        {/* 人工发布确认：登记作品身份以供后续 GEO 观测使用 */}
        {isPublish && manualHandoffPlatforms.length > 0 && (
          <div className="mb-4 rounded-xl bg-brand-canvas p-4">
            <div className="mb-3 flex items-center gap-2">
              <FileCheck size={15} className="text-brand-teal" />
              <h3 className="text-[13px] font-semibold text-brand-primary">逐平台发布作品记录</h3>
            </div>
            <div className="grid gap-3">
              {manualHandoffPlatforms.map((platform) => (
                <div key={platform} className="grid gap-2 rounded-lg border border-brand-ink/8 bg-brand-surface p-3 sm:grid-cols-2">
                  <strong className="text-[12px] text-brand-primary sm:col-span-2">
                    {getPlatformMeta(platform).label}
                  </strong>
                  <label className="grid gap-1 text-[11px] text-brand-secondary sm:col-span-2">
                    <span>公开作品链接</span>
                    <input
                      type="url"
                      required
                      value={publishedWorksInput[platform]?.workUrl ?? ''}
                      onChange={(event) => setPublishedWorksInput((current) => ({
                        ...current,
                        [platform]: { ...current[platform], workUrl: event.target.value },
                      }))}
                      placeholder="https://..."
                      aria-label={`${getPlatformMeta(platform).label}公开作品链接`}
                      className="min-h-10 rounded-lg border border-brand-ink/10 bg-white px-3 text-[12px] text-brand-primary placeholder:text-brand-faint focus:border-brand-teal focus:outline-none focus:ring-2 focus:ring-brand-teal/15"
                    />
                  </label>
                  <label className="grid gap-1 text-[11px] text-brand-secondary">
                    <span>发布时间（可留空）</span>
                    <input
                      type="datetime-local"
                      value={publishedWorksInput[platform]?.publishedAt ?? ''}
                      onChange={(event) => setPublishedWorksInput((current) => ({
                        ...current,
                        [platform]: { ...current[platform], publishedAt: event.target.value },
                      }))}
                      aria-label={`${getPlatformMeta(platform).label}发布时间`}
                      className="min-h-10 rounded-lg border border-brand-ink/10 bg-white px-3 text-[12px] text-brand-primary focus:border-brand-teal focus:outline-none focus:ring-2 focus:ring-brand-teal/15"
                    />
                  </label>
                  <label className="grid gap-1 text-[11px] text-brand-secondary">
                    <span>作品 ID（可留空）</span>
                    <input
                      type="text"
                      maxLength={200}
                      value={publishedWorksInput[platform]?.workId ?? ''}
                      onChange={(event) => setPublishedWorksInput((current) => ({
                        ...current,
                        [platform]: { ...current[platform], workId: event.target.value },
                      }))}
                      aria-label={`${getPlatformMeta(platform).label}作品 ID`}
                      className="min-h-10 rounded-lg border border-brand-ink/10 bg-white px-3 text-[12px] text-brand-primary focus:border-brand-teal focus:outline-none focus:ring-2 focus:ring-brand-teal/15"
                    />
                  </label>
                </div>
              ))}
            </div>
          </div>
        )}
        {isPublish && manualHandoffPlatforms.length === 0 && (
          <div className="mb-4 rounded-xl bg-brand-canvas p-4">
            <div className="mb-3 flex items-center gap-2">
              <FileCheck size={15} className="text-brand-teal" />
              <h3 className="text-[13px] font-semibold text-brand-primary">作品链接自动识别</h3>
            </div>
            <p className="text-[12px] leading-relaxed text-brand-secondary">
              系统会在自评时按最终标题自动识别已发布作品，无需现在手动填写链接。若个别平台识别失败，首评执行台会提示补填作品链接后重试。
            </p>
          </div>
        )}

        {/* 证据输入 + 快捷退回原因（自评节点隐藏，减少干扰） */}
        {!isFirstComment && (
          <div className="flex flex-col gap-3">
            <label className="text-[13px] font-semibold text-brand-primary" htmlFor="gate-evidence">
              {isPublish
                ? '确认记录（可选）'
                : isSelfReview ? '自评记录说明（可选）' : '核验说明 / 退回理由'}
            </label>
            <textarea
              id="gate-evidence"
              maxLength={2_000}
              className="min-h-[88px] w-full resize-y rounded-xl border border-brand-ink/10 bg-brand-surface p-3.5 text-[13px] text-brand-primary placeholder:text-brand-faint focus:border-brand-teal focus:outline-none focus:ring-2 focus:ring-brand-teal/15"
              placeholder={evidencePlaceholder}
              value={evidenceText}
              onChange={(event) => setEvidenceText(event.target.value)}
            />
            {!isSelfReview && <div className="flex flex-wrap items-center gap-2">
              <span className="text-[11px] text-brand-tertiary">快捷退回原因：</span>
              {reworkReasons.map((reason) => (
                <button
                  key={reason}
                  type="button"
                  onClick={() => setEvidenceText(reason)}
                  className="cursor-pointer rounded-full border border-brand-ink/10 bg-brand-surface px-2.5 py-1 text-[11px] font-medium text-brand-secondary transition-colors hover:border-brand-amber/40 hover:text-brand-amber"
                >
                  {reason}
                </button>
              ))}
            </div>}
          </div>
        )}

        {/* 其他门禁决策按钮 */}
        {!isFirstComment && !isSelfReview && (
          <>
            <div className="mt-5 flex flex-wrap items-center justify-between gap-3 border-t border-slate-100 pt-4 dark:border-slate-800">
              <div className="text-[11px] text-slate-400">
                {!isPublish && '退回需填写理由，智能体会根据批注修订底稿'}
              </div>
              <div className="flex items-center gap-2.5">
                {!isPublish && (
                  <Button
                    variant="secondary"
                    size="md"
                    disabled={isSubmitting || !evidenceText.trim()}
                    onClick={() => void submitDecision('rework')}
                    className="h-8.5 px-3.5 text-xs"
                  >
                    <RotateCcw size={13} />
                    退回重做
                  </Button>
                )}
                <Button
                  size="md"
                  loading={isSubmitting}
                  disabled={approveDisabled}
                  onClick={() => void submitDecision(decisionType)}
                  className="h-8.5 px-4 text-xs font-semibold bg-slate-900 text-white hover:bg-slate-800 dark:bg-slate-100 dark:text-slate-900 dark:hover:bg-white"
                >
                  {!isSubmitting && <CheckCheck size={14} />}
                  {approveLabel}
                </Button>
              </div>
            </div>
          </>
        )}
      </div>
    </Card>
  );
}
