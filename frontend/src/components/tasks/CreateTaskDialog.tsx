import { KNOWLEDGE_PACKS } from '../../utils/profileOptions';
import { useState, useRef, useEffect, useMemo, type ChangeEvent, type FormEvent, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import clsx from 'clsx';
import { toast } from 'sonner';
import { Check, X, UploadCloud, TrendingUp, Flame, ChevronDown } from 'lucide-react';
import { selectablePlatformCodes } from '../../utils/formatters';
import { getPlatformMeta } from '../../utils/platforms';
import { fetcher, useTasks, useTrendingTopics, useHotTopics, useKbDocs } from '../../api/fetcher';
import GeoTopicSuggestions from './GeoTopicSuggestions';
import { useGeoProject } from '../geo/GeoProjectContext';
import { geoTopicTaskInput, type GeoTopicSuggestion } from '../../utils/geoFeedback';
import { autoAdvanceTask, describeAdvancePause } from '../../utils/advance';
import type { TaskView } from '../../api/types';

type WorkflowMode = 'community';
type FoldKey = 'workflow' | 'knowledge' | null;

function FoldPicker({
  title,
  valueLabel,
  valueHint,
  open,
  onToggle,
  children,
}: {
  title: string;
  valueLabel: string;
  valueHint: string;
  open: boolean;
  onToggle: () => void;
  children: ReactNode;
}) {
  return (
    <div className="rounded-2xl border border-brand-ink/10 bg-brand-surface">
      <button
        type="button"
        aria-expanded={open}
        onClick={onToggle}
        className="flex w-full items-center gap-3 px-4 py-3 text-left"
      >
        <span className="w-[4.5rem] shrink-0 text-[13px] font-bold text-brand-secondary">{title}</span>
        <span className="min-w-0 flex-1">
          <strong className="block truncate text-[13px] text-brand-primary">{valueLabel}</strong>
          <span className="block truncate text-[11px] font-normal text-brand-tertiary">{valueHint}</span>
        </span>
        <ChevronDown
          size={16}
          className={clsx('shrink-0 text-brand-tertiary transition-transform', open && 'rotate-180')}
        />
      </button>
      {open ? <div className="border-t border-brand-ink/6 px-4 py-3">{children}</div> : null}
    </div>
  );
}


// Web uploads use bytes; the API and MCP bridge retain their character limits.
const MAX_DOCUMENT_BYTES = 256 * 1024;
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

export default function CreateTaskDialog({
  isOpen,
  onClose,
  initialFocus = '',
  initialTitle = '',
  initialGeoFeedback,
  initialProfileId,
}: {
  isOpen: boolean;
  onClose: () => void;
  initialFocus?: string;
  initialTitle?: string;
  initialGeoFeedback?: Record<string, unknown>;
  initialProfileId?: string;
}) {
  const [focus, setFocus] = useState('');
  const [title, setTitle] = useState('');
  const [platforms, setPlatforms] = useState<string[]>([]);
  const workflowMode: WorkflowMode = 'community';
  const [profileId, setProfileId] = useState('general');
  const [openFold, setOpenFold] = useState<FoldKey>(null);
  const [file, setFile] = useState<File | null>(null);
  const [error, setError] = useState('');
  const [isSubmitting, setIsSubmitting] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const submissionLock=useRef(false);
  const wasOpenRef = useRef(false);
  const [geoSuggestion, setGeoSuggestion] = useState<GeoTopicSuggestion | null>(null);
  const [geoPending, setGeoPending] = useState(false);
  const geoSelectionState = useRef({ pending: false, revision: 0 });
  const { selectedProjectId } = useGeoProject();
  const creationScope = useRef({ isOpen, selectedProjectId });
  // A scope that changes away and back must still invalidate an in-flight file
  // read; comparing only its final values would allow an obsolete task POST.
  if (creationScope.current.isOpen !== isOpen || creationScope.current.selectedProjectId !== selectedProjectId) {
    geoSelectionState.current.revision++;
  }
  creationScope.current = { isOpen, selectedProjectId };
  const activeGeoSuggestion = geoSuggestion?.lineage.project_id === selectedProjectId ? geoSuggestion : null;

  const handleGeoPendingChange = (pending: boolean) => {
    if (geoSelectionState.current.pending !== pending) geoSelectionState.current.revision++;
    geoSelectionState.current.pending = pending;
    setGeoPending(pending);
  };
  const handleGeoSelect = (suggestion: GeoTopicSuggestion | null) => {
    geoSelectionState.current.revision++;
    setGeoSuggestion(suggestion);
  };

  useEffect(() => { setGeoSuggestion(null); }, [isOpen, selectedProjectId]);
  const { mutate } = useTasks();
  const { data: trending } = isOpen
    ? useTrendingTopics(7, 5, profileId)
    : useTrendingTopics(7, 5, profileId, false);
  const { data: hotTopics } = useHotTopics(5, profileId);
  const { data: kbDocs } = useKbDocs();
  const kbCounts = useMemo(() => {
    const counts: Record<string, number> = {};
    for (const doc of kbDocs ?? []) {
      const pid = doc.profile_id || 'general';
      counts[pid] = (counts[pid] || 0) + 1;
    }
    return counts;
  }, [kbDocs]);

  useEffect(() => {
    if (!isOpen) {
      wasOpenRef.current = false;
      setFocus('');
      setTitle(initialTitle);
      setFile(null);
      setError('');
      setIsSubmitting(false);
      setProfileId('general');
      setOpenFold(null);
      return;
    }
    if (!wasOpenRef.current) {
      wasOpenRef.current = true;
      setFocus(initialFocus);
      if (initialProfileId) setProfileId(initialProfileId);
      setTitle(initialTitle || '');
    }
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        onClose();
      }
    };
    window.addEventListener('keydown', onKeyDown);

    return () => {
      document.body.style.overflow = previousOverflow;
      window.removeEventListener('keydown', onKeyDown);
    };
  }, [isOpen, onClose, initialFocus, initialTitle,initialProfileId]);
  if (!isOpen || typeof document === 'undefined') return null;

  const togglePlatform = (code: string) => {
    setPlatforms((prev) =>
      prev.includes(code) ? prev.filter((item) => item !== code) : [...prev, code],
    );
  };

  const handleFileChange = (event: ChangeEvent<HTMLInputElement>) => {
    const selected = event.target.files?.[0];
    if (!selected) return;
    if (!selected.name.toLowerCase().endsWith('.md')) {
      setError('仅支持上传 .md 文档');
      return;
    }
    if (selected.size === 0 || selected.size > MAX_DOCUMENT_BYTES) {
      setError(`文档必须为非空且不超过 ${MAX_DOCUMENT_BYTES / 1024}KB`);
      return;
    }
    setError('');
    setFile(selected);
  };

  const buildRequestPayload = async () => {
    if (platforms.length === 0) throw new Error('请至少选择一个后续发布平台');

    let referenceContent = '';
    let referenceName = '';

    if (file) {
      referenceName = file.name.replace(/\.md$/i, '').trim();
      try {
        const buffer = await file.arrayBuffer();
        referenceContent = new TextDecoder('utf-8', { fatal: true }).decode(buffer);
      } catch {
        throw new Error('MD 文档必须使用 UTF-8 编码读取失败');
      }
      if (!referenceContent.trim()) throw new Error('上传的 MD 文档不能为空');
    }

    const geoInput = geoTopicTaskInput(activeGeoSuggestion, focus, initialGeoFeedback);
    const feedback=geoInput.feedback as Record<string,unknown>|undefined;
    if(feedback?.source_type==='industry_baseline' && feedback.profile_id!==profileId)throw new Error('行业基线建议必须在原业务画像中创建，请切回对应画像');
    const cleanFocus = geoInput.focus;
    if (!referenceName && !cleanFocus) {
      throw new Error('请上传 MD 文档或补充选题方向');
    }
    const targetSummary = platforms
      .map((code) => getPlatformMeta(code).label)
      .join('、');
    const source = referenceName
      ? `基于已上传的《${referenceName}》参考材料`
      : `围绕“${cleanFocus}”`;
    const emphasis = referenceName && cleanFocus ? `，重点关注“${cleanFocus}”` : '';
    const researchBrief = '先明确目标受众、需求、产品或服务信息与传播目标，结合当前知识包和提供的素材生成选题候选；列出证据来源、内容角度与适用边界，缺少企业事实时提出待补充项，不引入无关行业资料';
    const userRequest = `${source}${emphasis}，面向${targetSummary}执行完整内容工作流。${researchBrief}；选题确认后，按目标平台自动完成事实核查、大纲、初稿、平台适配、文案质检、对应媒体生成、草稿填充与回读。最终是否发布由我在最终发布总审决定，系统不发布、不提交、不发送。`;
    const finalTitle =
      title.trim() || `${geoInput.title || referenceName || cleanFocus} · 选题确认`.substring(0, 200);
    return {
      title: finalTitle,
      user_request: userRequest,
      content_type: 'topic_analysis',
      target_platforms: platforms,
      profile_id: profileId,
      workflow_mode: workflowMode,
      skip_gates: [],
      initial_inputs: {
        ...(referenceContent
          ? {
              reference_document: {
                filename: file!.name,
                content: referenceContent,
              },
            }
          : {}),
        ...(geoInput.feedback ? { geo_feedback: geoInput.feedback } : {}),
      },
    };
  };

  const handleSubmit = async (event: FormEvent) => {
    event.preventDefault();
    if (isSubmitting || submissionLock.current) return;
    if (geoSelectionState.current.pending) {
      setError('正在读取 GEO 完整建议，请等待完成或取消读取后创建任务');
      return;
    }
    const geoRevision = geoSelectionState.current.revision;
    submissionLock.current=true;
    setError('');
    setIsSubmitting(true);
    let taskCreated = false;
    let dialogClosed = false;
    const closeDialog = () => {
      if (!dialogClosed) {
        dialogClosed = true;
        onClose();
      }
    };
    try {
      const payload = await buildRequestPayload();
      if (geoSelectionState.current.pending || geoSelectionState.current.revision !== geoRevision ||
          !creationScope.current.isOpen || creationScope.current.selectedProjectId !== selectedProjectId) {
        throw new Error('GEO 建议或创建页面已变化，请核对后重新创建任务');
      }
      const created = (await fetcher('/api/tasks', {
        method: 'POST',
        body: JSON.stringify(payload),
      })) as TaskView & {baseline_action?: {status?: string; reused?: boolean}};
      taskCreated = true;
      closeDialog();
      await mutate();
      if (created.baseline_action?.status === 'pending') {
        toast.warning('创作任务已建立，行动关联待恢复；再次采用同一建议会复用该任务。', {duration: 12000});
      }
      if (created.baseline_action?.reused) {
        toast.info(`已复用创作任务 ${created.task?.task_id || ''}，请在原任务查看或继续。`, {duration: 10000});
      }
      if (created.task?.task_id && !created.baseline_action?.reused) {
        const result = await autoAdvanceTask(created.task.task_id, { mutate });
        if (result.outcome === 'error') {
          const detail = extractErrorDetail(result.error, result.reason || '自动推进失败');
          toast.error(`任务已创建，但后续自动推进失败：${detail}`);
        } else if (result.outcome === 'needs_operator') {
          toast.warning(result.reason || '流程已暂停，请人工核对后再继续');
        } else if (result.outcome === 'pause') {
          // 按设计停在人工节点：必须说清楚，否则界面看着像还在跑
          toast.info(describeAdvancePause(result.stage), { duration: 8000 });
        }
      }
    } catch (err: unknown) {
      const detail = extractErrorDetail(err, '请检查后端连接');
      if (taskCreated) {
        closeDialog();
        toast.error(`任务已创建，但后续推进失败：${detail}`);
      } else {
        setError(err instanceof Error ? err.message : `创建任务失败，${detail}`);
      }
    } finally {
      submissionLock.current=false;
      setIsSubmitting(false);
    }
  };

  const dialog = (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="create-task-title"
      className="fixed inset-0 z-[99999] flex items-center justify-center bg-black/45 p-4 backdrop-blur-md"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        ref={panelRef}
        className="flex max-h-[85vh] w-full max-w-[720px] flex-col overflow-hidden rounded-3xl border border-brand-ink/8 bg-brand-surface shadow-[0_24px_80px_rgba(0,0,0,0.3)]"
        onMouseDown={(event) => event.stopPropagation()}
      >
        <div className="flex flex-none items-center justify-between gap-4 border-b border-brand-ink/6 px-6 py-4">
          <div>
            <h2 id="create-task-title" className="text-[18px] font-extrabold tracking-tight text-brand-primary">
              新建创作任务
            </h2>
            <p className="mt-1 text-[12px] text-brand-tertiary">
              上传 MD 材料，系统自动识别并给出选题；按 Esc 或点窗外可关闭
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭新建任务弹窗"
            title="关闭"
            className="grid h-10 w-10 flex-none cursor-pointer place-items-center rounded-xl border border-brand-ink/8 bg-brand-canvas text-brand-primary transition-colors hover:border-brand-teal/40 hover:text-brand-teal"
          >
            <X size={18} />
          </button>
        </div>

        <form onSubmit={handleSubmit} className="min-h-0 flex-1 overflow-y-auto px-6 py-5 custom-scrollbar">
          <div className="mb-5">
            <label
              className={clsx(
                'flex h-[132px] cursor-pointer flex-col items-center justify-center gap-2 rounded-xl border-[1.5px] border-dashed p-5 text-center transition',
                file
                  ? 'border-brand-teal bg-brand-tealSubtle/70'
                  : 'border-brand-ink/15 bg-brand-surface hover:border-brand-teal',
              )}
            >
              <UploadCloud size={26} className={file ? 'text-brand-teal' : 'text-brand-tertiary'} />
              <strong className="text-[14px] font-bold text-brand-primary">
                {file ? file.name : '选择或拖拽 Markdown 企业资料 / 产品说明 / 素材文档'}
              </strong>
              <small className="max-w-[340px] text-[11.5px] leading-relaxed text-brand-tertiary">
                {file
                  ? `已就绪 (${(file.size / 1024).toFixed(1)} KB)`
                  : `仅支持 UTF-8 .md，最大 ${MAX_DOCUMENT_BYTES / 1024} KB`}
              </small>
              <input
                ref={fileInputRef}
                type="file"
                className="hidden"
                accept=".md,text/markdown"
                onChange={handleFileChange}
              />
            </label>
          </div>

          <div className="mb-5 space-y-3">
            <div className="flex items-center justify-between gap-3 border-b border-brand-ink/6 pb-3">
              <span className="text-[12px] font-semibold text-brand-secondary">生产流程</span>
              <span className="text-[12px] text-brand-primary">审核后人工发布，复测 GEO 证据</span>
            </div>
            <FoldPicker
              title="知识库"
              valueLabel={KNOWLEDGE_PACKS.find((item) => item.id === profileId)?.label ?? '通用'}
              valueHint={
                kbCounts[profileId]
                  ? `${KNOWLEDGE_PACKS.find((item) => item.id === profileId)?.hint ?? ''} · ${kbCounts[profileId]} 份已入库`
                  : (KNOWLEDGE_PACKS.find((item) => item.id === profileId)?.hint ?? '不绑定垂直知识包')
              }
              open={openFold === 'knowledge'}
              onToggle={() => setOpenFold((prev) => (prev === 'knowledge' ? null : 'knowledge'))}
            >
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                {KNOWLEDGE_PACKS.map((item) => {
                  const count = kbCounts[item.id] ?? 0;
                  return (
                    <button
                      key={item.id}
                      type="button"
                      onClick={() => {
                        setProfileId(item.id);
                        setOpenFold(null);
                      }}
                      className={clsx(
                        'rounded-xl border p-3 text-left text-[12px] transition',
                        profileId === item.id
                          ? 'border-brand-teal bg-brand-tealSubtle/60'
                          : 'border-brand-ink/10 hover:border-brand-teal/40',
                      )}
                    >
                      <strong className="block text-[13px] text-brand-primary">{item.label}</strong>
                      <span className="text-[11px] font-normal text-brand-tertiary">{item.hint}</span>
                      <span className="mt-1 block text-[10px] text-brand-faint">
                        {count > 0 ? `${count} 份已入库` : '暂无入库'}
                      </span>
                    </button>
                  );
                })}
              </div>
              <p className="mt-2 text-[11px] text-brand-tertiary">创作检索只走所选知识包，互不串库。</p>
            </FoldPicker>
          </div>


          <label className="mb-5 flex flex-col gap-2 text-[13.5px] font-bold text-brand-primary">
            补充重点（可选）
            <textarea
              rows={3}
              value={focus}
              onChange={(event) => setFocus(event.target.value)}
              placeholder="例如：面向中小企业客户，说明服务能解决的问题、交付流程和选择依据。"
              className="w-full resize-y rounded-xl border border-brand-ink/10 bg-brand-surface p-3.5 text-[13.5px] font-normal text-brand-primary outline-none placeholder:text-brand-faint focus:border-brand-teal"
            />
          </label>

          {/* 平台热点 */}
          {hotTopics && hotTopics.count > 0 && (
            <div className="mb-5 rounded-2xl border border-amber-500/15 bg-amber-50/30 p-4">
              <div className="mb-3 flex items-center gap-2">
                <Flame size={14} className="text-amber-600" />
                <span className="text-[12px] font-bold text-amber-600">平台热点</span>
                <span className="text-[10px] text-brand-tertiary">实时 · 点击可填入</span>
              </div>
              <div className="flex flex-wrap gap-2">
                {hotTopics.results.map((item, idx) => (
                  <button
                    key={idx}
                    type="button"
                    onClick={() => {
                      setFocus((prev) => {
                        const trimmed = prev.trim();
                        return trimmed ? `${trimmed}；${item.title}` : item.title;
                      });
                    }}
                    className="cursor-pointer rounded-lg border border-amber-500/15 bg-white px-3 py-1.5 text-[12px] font-medium text-brand-primary transition-all hover:-translate-y-0.5 hover:border-amber-500/40 hover:shadow-sm"
                    title={`热度 ${item.hot_value.toLocaleString()} | ${item.category}`}
                  >
                    {item.title.length > 30 ? item.title.slice(0, 30) + '...' : item.title}
                  </button>
                ))}
              </div>
            </div>
          )}
          <GeoTopicSuggestions selected={activeGeoSuggestion} onSelect={handleGeoSelect} onPendingChange={handleGeoPendingChange} />


          {/* 我的高表现作品 */}
          {trending && trending.count > 0 && (
            <div className="mb-5 rounded-2xl border border-brand-teal/15 bg-brand-tealSubtle/30 p-4">
              <div className="mb-3 flex items-center gap-2">
                <TrendingUp size={14} className="text-brand-teal" />
                <span className="text-[12px] font-bold text-brand-teal">我的高表现作品</span>
                <span className="text-[10px] text-brand-tertiary">点击可填入</span>
              </div>
              <div className="flex flex-wrap gap-2">
                {trending.results.map((item, idx) => (
                  <button
                    key={idx}
                    type="button"
                    onClick={() => {
                      setFocus((prev) => {
                        const trimmed = prev.trim();
                        return trimmed ? `${trimmed}；${item.topic}` : item.topic;
                      });
                    }}
                    className="cursor-pointer rounded-lg border border-brand-ink/8 bg-brand-surface px-3 py-1.5 text-[12px] font-medium text-brand-primary transition-all hover:-translate-y-0.5 hover:border-brand-teal/40 hover:shadow-sm"
                    title={`阅读 ${(item.reads ?? 0).toLocaleString()} | 点赞 ${(item.likes ?? 0).toLocaleString()}`}
                  >
                    {item.topic.length > 30 ? item.topic.slice(0, 30) + '...' : item.topic}
                  </button>
                ))}
              </div>
            </div>
          )}

          <fieldset className="mb-5 rounded-2xl border border-brand-ink/10 bg-brand-surface p-4">
            <legend className="px-2 text-[13px] font-bold text-brand-secondary">目标平台（可多选）</legend>
            <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
              {selectablePlatformCodes.map((code) => {
                const meta = getPlatformMeta(code);
                const checked = platforms.includes(code);
                return (
                  <button
                    key={code}
                    type="button"
                    role="checkbox"
                    aria-checked={checked}
                    onClick={() => togglePlatform(code)}
                    className={clsx(
                      'group flex cursor-pointer items-center gap-3 rounded-2xl border p-3 text-left transition-all',
                      'hover:-translate-y-0.5 hover:shadow-platform-card-hover',
                      checked
                        ? 'border-brand-teal/60 bg-brand-tealSubtle/50 shadow-platform-card'
                        : 'border-brand-ink/8 bg-brand-elevated hover:border-brand-ink/20',
                    )}
                  >
                    <span
                      className="grid h-10 w-10 flex-none place-items-center rounded-xl text-[15px] font-extrabold text-white shadow-sm"
                      style={{ background: meta.tile }}
                    >
                      {meta.glyph}
                    </span>
                    <span className="min-w-0 flex-1 truncate text-[13px] font-bold text-brand-primary">
                      {meta.label}
                    </span>
                    <span
                      className={clsx(
                        'grid h-5 w-5 flex-none place-items-center rounded-full border-2 transition-colors',
                        checked
                          ? 'border-brand-teal bg-brand-teal text-white'
                          : 'border-brand-ink/20 text-transparent group-hover:border-brand-teal/50',
                      )}
                    >
                      <Check size={12} strokeWidth={3.5} />
                    </span>
                  </button>
                );
              })}
            </div>
            {platforms.length === 0 && (
              <p className="mt-2.5 text-[11.5px] text-brand-tertiary">请至少选择一个目标平台后开启创建。</p>
            )}
          </fieldset>

          <label className="mb-2 flex flex-col gap-2 text-[13.5px] font-bold text-brand-primary">
            任务名称（可选）
            <input
              type="text"
              value={title}
              onChange={(event) => setTitle(event.target.value)}
              placeholder="默认按材料和目标自动生成"
              className="w-full rounded-xl border border-brand-ink/10 bg-brand-surface p-3.5 text-[13.5px] font-normal text-brand-primary outline-none placeholder:text-brand-faint focus:border-brand-teal"
            />
          </label>

          {error ? (
            <p className="mt-3 rounded-lg bg-brand-redSubtle px-3 py-2 text-[13px] font-bold text-brand-red">
              {error}
            </p>
          ) : null}
        </form>

        <div className="flex flex-none items-center justify-end gap-3 border-t border-brand-ink/6 px-6 py-3.5">
          <button
            type="button"
            onClick={onClose}
            className="min-h-[40px] cursor-pointer rounded-xl border border-brand-ink/10 bg-brand-surface px-4.5 text-[13px] font-bold text-brand-primary transition-colors hover:bg-brand-canvas"
          >
            取消
          </button>
          <button
            type="button"
            disabled={isSubmitting || geoPending || platforms.length === 0}
            onClick={() => {
              void handleSubmit({ preventDefault() {} } as FormEvent);
            }}
            className={clsx(
              'min-h-[40px] rounded-xl px-5 text-[13px] font-bold text-white',
              isSubmitting || geoPending || platforms.length === 0
                ? 'cursor-not-allowed bg-brand-ink/30'
                : 'cursor-pointer bg-brand-inverted shadow-md hover:opacity-90',
            )}
          >
            {isSubmitting
              ? '创建中...'
              : geoPending ? '正在读取 GEO 建议…' : platforms.length > 0
                ? `创建任务（已选 ${platforms.length} 个平台）`
                : '创建任务'}
          </button>
        </div>
      </div>
    </div>
  );

  return createPortal(dialog, document.body);
}
