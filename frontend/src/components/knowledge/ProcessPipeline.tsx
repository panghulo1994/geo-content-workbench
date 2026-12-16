import { useState } from 'react';
import { useKbFiles, fetcher } from '../../api/fetcher';
import Button from '../ui/Button';
import Badge from '../ui/Badge';
import {
  Cpu,
  CheckCircle2,
  Eye,
  RefreshCw,
  Sparkles,
  RotateCcw,
  Trash2,
  Layers,
  Loader2,
  CheckCircle,
  AlertCircle,
} from 'lucide-react';
import { toast } from 'sonner';

// 批量处理并发限制（3并发，避免大模型 API 被速率限制）
const BATCH_CONCURRENCY = 3;

export default function ProcessPipeline({
  onPreviewFile,
}: {
  onPreviewFile: (fileId: string) => void;
}) {
  const { data: files, isLoading, mutate } = useKbFiles();
  const [subTab, setSubTab] = useState<'pending' | 'ready' | 'done'>('pending');
  const [processingId, setProcessingId] = useState<string | null>(null);
  const [batchActionRunning, setBatchActionRunning] = useState(false);
  const [batchProgress, setBatchProgress] = useState<{
    label: string;
    total: number;
    current: number;
    success: number;
    failed: number;
  } | null>(null);

  const fileList = Array.isArray(files) ? files : [];

  // 状态分组
  // pending: uploaded, analyzing, analyzed, processing, *_failed
  const pendingFiles = fileList.filter(
    (f) =>
      ['uploaded', 'analyzing', 'analyzed', 'processing'].includes(f.status) ||
      f.status.endsWith('_failed'),
  );

  // ready: processed, reviewed, needs_review
  const readyFiles = fileList.filter((f) =>
    ['processed', 'reviewed', 'needs_review'].includes(f.status),
  );

  // done: ingested
  const doneFiles = fileList.filter((f) => f.status === 'ingested');

  // 单文件 AI 识别 (第1步)
  const handleAnalyze = async (fileId: string) => {
    setProcessingId(fileId);
    try {
      await fetcher(`/api/kb/analyze/${fileId}`, { method: 'POST' });
      toast.success('AI 识别完成，提取元数据成功！');
      await mutate();
    } catch (err: unknown) {
      toast.error(err instanceof Error ? err.message : '识别失败');
    } finally {
      setProcessingId(null);
    }
  };

  // 单文件 AI 整理 + 质检 (第2+3步)
  const handleProcess = async (fileId: string) => {
    setProcessingId(fileId);
    try {
      await fetcher(`/api/kb/process/${fileId}`, { method: 'POST' });
      toast.success('AI 整理与质检完成，已转入待确认状态！');
      await mutate();
    } catch (err: unknown) {
      toast.error(err instanceof Error ? err.message : '整理失败');
    } finally {
      setProcessingId(null);
    }
  };

  // 并发批量执行管道任务
  const runBatchPipeline = async (
    targetFiles: typeof pendingFiles,
    actionType: 'analyze' | 'process',
    actionName: string,
  ) => {
    if (targetFiles.length === 0) {
      toast.info(`暂无需要${actionName}的文件`);
      return;
    }

    setBatchActionRunning(true);
    const total = targetFiles.length;
    let completed = 0;
    let success = 0;
    let failed = 0;

    setBatchProgress({
      label: actionName,
      total,
      current: 0,
      success: 0,
      failed: 0,
    });

    let index = 0;
    const worker = async () => {
      while (index < targetFiles.length) {
        const item = targetFiles[index++];
        try {
          if (actionType === 'analyze') {
            await fetcher(`/api/kb/analyze/${item.file_id}`, { method: 'POST' });
          } else {
            await fetcher(`/api/kb/process/${item.file_id}`, { method: 'POST' });
          }
          success++;
        } catch {
          failed++;
        } finally {
          completed++;
          setBatchProgress({
            label: actionName,
            total,
            current: Math.min(completed, total),
            success,
            failed,
          });
        }
      }
    };

    try {
      const workers = Array.from(
        { length: Math.min(BATCH_CONCURRENCY, targetFiles.length) },
        () => worker(),
      );
      await Promise.all(workers);
      toast.success(`批量${actionName}完成：成功 ${success} 份${failed > 0 ? `，失败 ${failed} 份` : ''}`);
      await mutate();
    } catch (err: unknown) {
      toast.error(err instanceof Error ? err.message : `批量${actionName}发生异常`);
    } finally {
      setBatchActionRunning(false);
      setBatchProgress(null);
    }
  };

  // 一键批量 AI 识别
  const handleBatchAnalyze = async () => {
    const targets = pendingFiles.filter((f) => f.status === 'uploaded' || f.status === 'analyze_failed');
    await runBatchPipeline(targets, 'analyze', 'AI 识别与元数据提取');
  };

  // 一键批量 AI 整理 + 质检
  const handleBatchProcess = async () => {
    const targets = pendingFiles.filter((f) =>
      ['uploaded', 'analyzed', 'process_failed', 'review_failed'].includes(f.status),
    );
    await runBatchPipeline(targets, 'process', 'AI 整理与质量审查');
  };

  // 单文件确认入库
  const handleConfirm = async (fileId: string) => {
    setProcessingId(fileId);
    try {
      await fetcher(`/api/kb/confirm/${fileId}`, { method: 'POST' });
      toast.success('文档已正式入库并建立索引！');
      await mutate();
    } catch (err: unknown) {
      toast.error(err instanceof Error ? err.message : '入库失败');
    } finally {
      setProcessingId(null);
    }
  };

  // 全部批量入库
  const handleConfirmAll = async () => {
    setBatchActionRunning(true);
    try {
      await fetcher('/api/kb/confirm-all', { method: 'POST' });
      toast.success('已将所有待确认文档批量入库！');
      await mutate();
    } catch (err: unknown) {
      toast.error(err instanceof Error ? err.message : '批量入库失败');
    } finally {
      setBatchActionRunning(false);
    }
  };

  // 重置状态
  const handleReset = async (fileId: string) => {
    try {
      await fetcher(`/api/kb/reset/${fileId}`, { method: 'POST' });
      toast.info('文件状态已重置');
      await mutate();
    } catch (err: unknown) {
      toast.error(err instanceof Error ? err.message : '重置失败');
    }
  };

  // 删除文件
  const handleDelete = async (fileId: string) => {
    if (!confirm('确定要删除此文件吗？')) return;
    try {
      await fetcher(`/api/kb/files/${fileId}`, { method: 'DELETE' });
      toast.success('文件已删除');
      await mutate();
    } catch (err: unknown) {
      toast.error(err instanceof Error ? err.message : '删除失败');
    }
  };

  const currentDisplayList =
    subTab === 'pending' ? pendingFiles : subTab === 'ready' ? readyFiles : doneFiles;

  return (
    <div className="space-y-6">
      {/* 顶部三段式流水线切换器 */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-1.5 rounded-xl border border-brand-ink/6 bg-brand-canvas p-1">
          <button
            onClick={() => setSubTab('pending')}
            className={`flex items-center gap-1.5 rounded-lg px-3.5 py-1.5 text-xs font-bold transition-all ${
              subTab === 'pending'
                ? 'bg-brand-surface text-brand-primary shadow-xs'
                : 'text-brand-tertiary hover:text-brand-primary'
            }`}
          >
            <Cpu size={13} className="text-amber-500" />
            待处理 ({pendingFiles.length})
          </button>

          <button
            onClick={() => setSubTab('ready')}
            className={`flex items-center gap-1.5 rounded-lg px-3.5 py-1.5 text-xs font-bold transition-all ${
              subTab === 'ready'
                ? 'bg-brand-surface text-brand-primary shadow-xs'
                : 'text-brand-tertiary hover:text-brand-primary'
            }`}
          >
            <Sparkles size={13} className="text-blue-500" />
            待核对入库 ({readyFiles.length})
          </button>

          <button
            onClick={() => setSubTab('done')}
            className={`flex items-center gap-1.5 rounded-lg px-3.5 py-1.5 text-xs font-bold transition-all ${
              subTab === 'done'
                ? 'bg-brand-surface text-brand-primary shadow-xs'
                : 'text-brand-tertiary hover:text-brand-primary'
            }`}
          >
            <CheckCircle2 size={13} className="text-brand-teal" />
            已完成归档 ({doneFiles.length})
          </button>
        </div>

        {/* 顶部批量操作区 */}
        <div className="flex flex-wrap items-center gap-2">
          {subTab === 'pending' && pendingFiles.length > 0 && (
            <>
              <Button
                variant="secondary"
                size="sm"
                loading={batchActionRunning}
                onClick={handleBatchAnalyze}
                title="并发执行 AI 自动提取元数据"
              >
                <Sparkles size={13} className="mr-1 text-purple-600" />
                批量 AI 识别 ({pendingFiles.filter((f) => f.status === 'uploaded').length})
              </Button>

              <Button
                variant="primary"
                size="sm"
                loading={batchActionRunning}
                onClick={handleBatchProcess}
                title="并发执行 AI 清洗整理、知识切片与质量质检"
              >
                <Cpu size={13} className="mr-1" />
                一键批量 AI 整理+质检 ({pendingFiles.length})
              </Button>
            </>
          )}

          {subTab === 'ready' && readyFiles.length > 0 && (
            <Button
              variant="primary"
              size="sm"
              loading={batchActionRunning}
              onClick={handleConfirmAll}
            >
              <CheckCircle2 size={13} className="mr-1" />
              全部确认并入库 ({readyFiles.length})
            </Button>
          )}

          <button
            onClick={() => mutate()}
            disabled={isLoading || batchActionRunning}
            className="flex h-8 w-8 items-center justify-center rounded-lg border border-brand-ink/6 text-brand-tertiary hover:bg-brand-elevated hover:text-brand-primary"
            title="刷新文件列表"
          >
            <RefreshCw size={13} className={isLoading ? 'animate-spin' : ''} />
          </button>
        </div>
      </div>

      {/* 批量处理实时进度条 */}
      {batchProgress && (
        <div className="rounded-[22px] border border-brand-teal/20 bg-brand-tealSubtle/30 p-5 shadow-xs">
          <div className="flex items-center justify-between text-xs font-bold text-brand-primary mb-2">
            <span className="flex items-center gap-2">
              <Loader2 size={15} className="animate-spin text-brand-teal" />
              正在并发执行【{batchProgress.label}】... ({batchProgress.current} / {batchProgress.total})
            </span>
            <span className="font-mono text-brand-teal">
              {Math.round((batchProgress.current / batchProgress.total) * 100)}%
            </span>
          </div>
          <div className="h-2 w-full overflow-hidden rounded-full bg-brand-ink/10">
            <div
              className="h-full bg-brand-teal transition-all duration-300 rounded-full"
              style={{
                width: `${Math.round((batchProgress.current / batchProgress.total) * 100)}%`,
              }}
            />
          </div>
          <div className="mt-2.5 flex items-center justify-between text-[11px] text-brand-secondary">
            <div className="flex items-center gap-4">
              <span className="flex items-center gap-1 text-emerald-600">
                <CheckCircle size={12} /> 成功: {batchProgress.success}
              </span>
              {batchProgress.failed > 0 && (
                <span className="flex items-center gap-1 text-rose-500">
                  <AlertCircle size={12} /> 失败: {batchProgress.failed}
                </span>
              )}
            </div>
            <span className="text-brand-tertiary font-mono">
              并发通道: {BATCH_CONCURRENCY} 路并行
            </span>
          </div>
        </div>
      )}

      {/* 流水线文件列表 */}
      <div className="rounded-[22px] border border-brand-ink/5 bg-brand-surface p-6 shadow-[0_8px_30px_rgba(0,0,0,0.02)]">
        {isLoading ? (
          <div className="py-16 text-center text-xs text-brand-tertiary">正在加载流水线状态...</div>
        ) : currentDisplayList.length === 0 ? (
          <div className="flex flex-col items-center justify-center py-16 text-center">
            <div className="flex h-12 w-12 items-center justify-center rounded-2xl bg-brand-canvas text-brand-tertiary mb-3">
              <Layers size={20} />
            </div>
            <p className="text-xs font-medium text-brand-secondary">当前状态下无待处理文件</p>
            <p className="mt-1 text-[11px] text-brand-tertiary">可通过“文件上传”将新材料推入流水线</p>
          </div>
        ) : (
          <div className="space-y-3">
            {currentDisplayList.map((file) => {
              const isWorking = processingId === file.file_id || batchActionRunning;
              const isFailed = file.status.endsWith('_failed');

              return (
                <div
                  key={file.file_id}
                  className="flex flex-col md:flex-row md:items-center justify-between gap-4 rounded-2xl border border-brand-ink/6 bg-brand-canvas/30 p-4 transition-all hover:bg-brand-canvas/70 hover:border-brand-ink/10"
                >
                  <div className="min-w-0 space-y-1 flex-1">
                    <div className="flex items-center gap-2">
                      <Badge
                        tone={
                          file.status === 'ingested'
                            ? 'success'
                            : isFailed
                              ? 'danger'
                              : file.status === 'needs_review'
                                ? 'warning'
                                : 'info'
                        }
                      >
                        {file.status}
                      </Badge>
                      {file.industry && (
                        <span className="rounded bg-brand-surface px-1.5 py-0.5 text-[10px] font-medium text-brand-secondary border border-brand-ink/5">
                          {file.industry}
                        </span>
                      )}
                      <span className="text-[11px] text-brand-tertiary font-mono">
                        {file.uploaded_at || '今日'}
                      </span>
                    </div>

                    <h4
                      className="truncate text-xs font-bold text-brand-primary"
                      title={file.metadata?.title || file.filename}
                    >
                      {file.metadata?.title || file.filename}
                    </h4>

                    {file.metadata?.summary && (
                      <p className="line-clamp-1 text-[11px] text-brand-tertiary">
                        {file.metadata.summary}
                      </p>
                    )}
                  </div>

                  {/* 动态操作按钮 */}
                  <div className="flex flex-wrap items-center gap-2 shrink-0">
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => onPreviewFile(file.file_id)}
                    >
                      <Eye size={13} className="mr-1 text-brand-teal" />
                      预览/编辑
                    </Button>

                    {file.status === 'uploaded' && (
                      <Button
                        variant="secondary"
                        size="sm"
                        loading={isWorking}
                        onClick={() => handleAnalyze(file.file_id)}
                      >
                        <Sparkles size={13} className="mr-1 text-purple-600" />
                        AI 识别
                      </Button>
                    )}

                    {['analyzed', 'uploaded'].includes(file.status) && (
                      <Button
                        variant="primary"
                        size="sm"
                        loading={isWorking}
                        onClick={() => handleProcess(file.file_id)}
                      >
                        <Cpu size={13} className="mr-1" />
                        AI 整理+质检
                      </Button>
                    )}

                    {['processed', 'reviewed', 'needs_review'].includes(file.status) && (
                      <Button
                        variant="primary"
                        size="sm"
                        loading={isWorking}
                        onClick={() => handleConfirm(file.file_id)}
                      >
                        <CheckCircle2 size={13} className="mr-1" />
                        确认入库
                      </Button>
                    )}

                    {isFailed && (
                      <Button
                        variant="secondary"
                        size="sm"
                        onClick={() => handleReset(file.file_id)}
                      >
                        <RotateCcw size={13} className="mr-1" />
                        重置
                      </Button>
                    )}

                    <button
                      onClick={() => handleDelete(file.file_id)}
                      className="flex h-8 w-8 items-center justify-center rounded-lg text-brand-tertiary hover:bg-red-500/10 hover:text-red-500"
                      title="删除"
                    >
                      <Trash2 size={13} />
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}
